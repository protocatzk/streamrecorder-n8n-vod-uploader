import asyncio
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "vod-uploader"))

from job_store import JobStore


class JobStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmpdir = tempfile.TemporaryDirectory(prefix="vod_jobstore_test_")
        self.base_dir = self._tmpdir.name
        self.store = JobStore(self.base_dir, done_ttl_days=14, stale_days=3, failed_ttl_days=30)

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_lifecycle_create_run_fail_complete(self) -> None:
        payload = {"source": "streamrecorder", "recording_id": "rec-1", "download_url": "https://example.invalid/v.mp4"}
        key = JobStore.key_for(payload)

        rec = self.store.create(key, payload, "rec-1")
        self.assertEqual(rec["status"], "queued")
        self.assertTrue(os.path.isdir(rec["job_dir"]))

        rec = self.store.mark_running(key, stage="downloading")
        self.assertEqual(rec["status"], "running")
        self.assertEqual(rec["attempts"], 1)
        self.assertEqual(rec["stage"], "downloading")

        self.store.fail(key, "temporary error")
        failed = self.store.get(key)
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["error"], "temporary error")
        self.assertEqual(self.store.pending(), [])

        # Nach Reload bleibt der fehlgeschlagene Job erhalten.
        reloaded = JobStore(self.base_dir)
        self.assertEqual(reloaded.get(key)["status"], "failed")

        reloaded.complete(key, remember=True)
        self.assertIsNone(reloaded.get(key))
        self.assertTrue(reloaded.is_done(key))
        self.assertFalse(os.path.exists(rec["job_dir"]))

    def test_pending_returns_only_queued_and_running_sorted(self) -> None:
        k1 = "k1"
        k2 = "k2"
        k3 = "k3"
        self.store.create(k1, {"download_url": "u1"}, "1")
        self.store.create(k2, {"download_url": "u2"}, "2")
        self.store.create(k3, {"download_url": "u3"}, "3")
        self.store.update(k1, created_at="2026-01-02T00:00:00+00:00")
        self.store.update(k2, created_at="2026-01-01T00:00:00+00:00", status="running")
        self.store.fail(k3, "boom")

        pending_keys = [r["key"] for r in self.store.pending()]
        self.assertEqual(pending_keys, [k2, k1])

    def test_ttl_pruning_removes_expired_done_failed_and_stale_dirs(self) -> None:
        now = time.time()
        done_file = os.path.join(self.base_dir, "done.json")
        with open(done_file, "w", encoding="utf-8") as fh:
            json.dump({"old_done": now - 20 * 86400, "fresh_done": now}, fh)

        jobs_file = os.path.join(self.base_dir, "jobs.json")
        with open(jobs_file, "w", encoding="utf-8") as fh:
            json.dump(
                {
                    "old_failed": {
                        "key": "old_failed",
                        "status": "failed",
                        "updated_at": "2020-01-01T00:00:00+00:00",
                    },
                    "fresh_failed": {
                        "key": "fresh_failed",
                        "status": "failed",
                        "updated_at": "2099-01-01T00:00:00+00:00",
                    },
                },
                fh,
            )

        stale_dir = os.path.join(self.base_dir, "jobs", "orphan_stale")
        fresh_dir = os.path.join(self.base_dir, "jobs", "orphan_fresh")
        os.makedirs(stale_dir, exist_ok=True)
        os.makedirs(fresh_dir, exist_ok=True)
        old_ts = now - 10 * 86400
        os.utime(stale_dir, (old_ts, old_ts))

        pruned = JobStore(self.base_dir, done_ttl_days=14, stale_days=3, failed_ttl_days=30)
        self.assertFalse(pruned.is_done("old_done"))
        self.assertTrue(pruned.is_done("fresh_done"))
        self.assertIsNone(pruned.get("old_failed"))
        self.assertIsNotNone(pruned.get("fresh_failed"))
        self.assertFalse(os.path.exists(stale_dir))
        self.assertTrue(os.path.exists(fresh_dir))

    def test_async_methods_persist_and_append_vod_index(self) -> None:
        async def run():
            key = "streamrecorder:async-1"
            await self.store.acreate(key, {"download_url": "https://example.invalid/a.mp4"}, "async-1")
            await self.store.amark_running(key, stage="uploading")
            await self.store.aupdate(key, uploaded_message_ids=[42])
            await self.store.aappend_vod_index({"key": key, "topic_id": 7, "message_id": 99})
            await self.store.afail(key, "fwd failed")

            reloaded = JobStore(self.base_dir)
            rec = reloaded.get(key)
            self.assertEqual(rec["status"], "failed")
            self.assertEqual(rec["uploaded_message_ids"], [42])
            self.assertEqual(rec["attempts"], 1)

            with open(self.store.vod_index_file, "r", encoding="utf-8") as fh:
                rows = [json.loads(line) for line in fh if line.strip()]
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["topic_id"], 7)

            await self.store.acomplete(key, remember=True)
            self.assertTrue(JobStore(self.base_dir).is_done(key))

        asyncio.run(run())


if __name__ == "__main__":
    unittest.main()
