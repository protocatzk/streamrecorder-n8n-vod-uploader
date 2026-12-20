import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from job_store import JobStore  # noqa: E402
from migrate_to_sqlite import migrate  # noqa: E402
from state_db import StateDB  # noqa: E402


class StateDBAndMigrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="vod_sqlite_test_")
        self.base = Path(self._tmpdir.name)
        self.db_path = self.base / "state.db"

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_state_db_roundtrip_and_atomic_claim(self) -> None:
        db = StateDB(str(self.db_path))
        try:
            self.assertEqual(db.get_schema_version(), 1)
            db.upsert_job({
                "key": "k1",
                "job_id": "j1",
                "payload": {"source": "streamrecorder", "download_url": "https://example.invalid/1.mp4"},
                "status": "queued",
                "stage": "queued",
                "created_at": "2026-01-01T00:00:00+00:00",
                "updated_at": "2026-01-01T00:00:00+00:00",
            })
            claimed = db.claim_next_queued_job()
            self.assertIsNotNone(claimed)
            self.assertEqual(claimed["key"], "k1")
            self.assertEqual(claimed["status"], "running")
            self.assertEqual(claimed["attempts"], 1)
            # Zweites Claiming liefert None (kein Doppel-Claim).
            self.assertIsNone(db.claim_next_queued_job())

            db.complete_job_atomic("k1", remember=True)
            self.assertIsNone(db.get_job("k1"))
            self.assertTrue(db.is_done("k1"))

            # VOD-Index dedupliziert auf (topic_id, message_id)
            db.append_vod_index({"topic_id": 10, "message_id": 20, "title": "First"})
            db.append_vod_index({"topic_id": 10, "message_id": 20, "title": "Updated"})
            self.assertEqual(db.stats()["vod_index"], 1)

            # RSS, Sessions, Cancelled, Topics
            db.save_rss_state({"version": 2, "initialized": True, "feeds": {"u": {"t": "F"}}, "items": {"a": {"s": "archived", "t": 10}}})
            self.assertEqual(db.load_rss_state()["items"]["a"]["s"], "archived")
            db.save_sessions({"sid1": {"user": "@u", "created_at": 100.0, "expires_at": 200.0}})
            self.assertEqual(db.load_sessions()["sid1"]["user"], "@u")
            db.save_cancelled_jobs({"c1": 123.0})
            self.assertEqual(db.load_cancelled_jobs()["c1"], 123.0)
            db.save_topics({"-1001": {"@alpha": 5}})
            self.assertEqual(db.load_topics()["-1001"]["@alpha"], 5)
        finally:
            db.close()

    def test_job_store_with_sqlite_backend(self) -> None:
        db = StateDB(str(self.db_path))
        try:
            async def run():
                store = JobStore(str(self.base / "jobs_root"), db=db)
                await store.acreate("k-sql", {"download_url": "https://example.invalid/x.mp4"}, "j-sql")
                await store.amark_running("k-sql", stage="uploading")
                await store.aupdate("k-sql", uploaded_message_ids=[77])
                await store.aappend_vod_index({"key": "k-sql", "topic_id": 3, "message_id": 88, "title": "SQL VOD"})
                await store.afail("k-sql", "err")

                reloaded = JobStore(str(self.base / "jobs_root"), db=db)
                self.assertEqual(reloaded.get("k-sql")["status"], "failed")
                self.assertEqual(reloaded.get("k-sql")["uploaded_message_ids"], [77])
                await reloaded.acomplete("k-sql", remember=True)
                self.assertTrue(JobStore(str(self.base / "jobs_root"), db=db).is_done("k-sql"))
                self.assertEqual(db.stats()["vod_index"], 1)

            asyncio.run(run())
        finally:
            db.close()

    def test_migrate_to_sqlite_is_idempotent_and_preserves_newer_db_state(self) -> None:
        state_dir = self.base / "state_data"
        state_dir.mkdir(parents=True, exist_ok=True)
        rss_file = self.base / "rss_state.json"
        topics_file = self.base / "topics_cache.json"

        now = time.time()
        (state_dir / "jobs.json").write_text(json.dumps({
            "k1": {"key": "k1", "job_id": "1", "status": "failed", "payload": {"download_url": "u1"}},
        }), encoding="utf-8")
        (state_dir / "done.json").write_text(json.dumps({"d1": now}), encoding="utf-8")
        (state_dir / "vod_index.jsonl").write_text(
            json.dumps({"topic_id": 1, "message_id": 100, "title": "Old VOD"}) + "\n",
            encoding="utf-8",
        )
        (state_dir / "sessions.json").write_text(json.dumps({
            "live": {"user": "@ok", "created_at": now, "expires_at": now + 3600},
            "dead": {"user": "@expired", "created_at": now - 90000, "expires_at": now - 10},
        }), encoding="utf-8")
        (state_dir / "cancelled_jobs.json").write_text(json.dumps({"cx": now}), encoding="utf-8")
        rss_file.write_text(json.dumps({
            "version": 2,
            "initialized": True,
            "feeds": {"f1": {"t": "Feed 1"}},
            "items": {"r1": {"s": "retry", "t": 10, "first": 10, "ch": "C", "ti": "T"}},
        }), encoding="utf-8")
        topics_file.write_text(json.dumps({"-1009": {"@streamer": 42}}), encoding="utf-8")

        # 1. Lauf
        stats1 = migrate(state_dir, self.db_path, rss_file, topics_file)
        self.assertEqual(stats1["jobs"], 1)
        self.assertEqual(stats1["done_jobs"], 1)
        self.assertEqual(stats1["vod_index"], 1)
        self.assertEqual(stats1["rss_items"], 1)
        self.assertEqual(stats1["sessions"], 1)  # abgelaufene Session wurde gefiltert
        self.assertEqual(stats1["cancelled_jobs"], 1)
        self.assertEqual(stats1["topics"], 1)

        # Neueren DB-Zustand simulieren (r1 ist inzwischen archived).
        db = StateDB(str(self.db_path))
        rss = db.load_rss_state()
        rss["items"]["r1"]["s"] = "archived"
        db.save_rss_state(rss)
        db.close()

        # 2. Lauf (idempotent): darf nichts verdoppeln und DB-Stand nicht zurücksetzen!
        stats2 = migrate(state_dir, self.db_path, rss_file, topics_file)
        self.assertEqual(stats1, stats2)
        db2 = StateDB(str(self.db_path))
        try:
            self.assertEqual(db2.load_rss_state()["items"]["r1"]["s"], "archived")
        finally:
            db2.close()


if __name__ == "__main__":
    unittest.main()
