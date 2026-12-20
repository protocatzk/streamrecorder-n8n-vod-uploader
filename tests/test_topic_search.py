import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))
from state_db import StateDB  # noqa: E402


def _load_topic_search(env_overrides: dict[str, str]):
    spec = importlib.util.spec_from_file_location(
        "topic_search_app_isolated",
        str(REPO_ROOT / "topic-search" / "app.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env_overrides, clear=False):
        spec.loader.exec_module(mod)
    return mod


class TopicSearchTests(unittest.TestCase):
    def test_reads_sqlite_readonly_and_falls_back_to_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_search_test_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            topics_json = base / "topics_cache.json"
            vod_jsonl = base / "vod_index.jsonl"
            jobs_json = base / "jobs.json"

            # 1. Legacy-Datei-Modus (noch keine state.db vorhanden)
            topics_json.write_text(json.dumps({"-10099": {"@LegacyStreamer": 12}}), encoding="utf-8")
            vod_jsonl.write_text(
                json.dumps({"topic_id": 12, "message_id": 200, "title": "Legacy VOD", "finished_at": "2026-01-01T00:00:00+00:00"}) + "\n",
                encoding="utf-8",
            )
            jobs_json.write_text("{}", encoding="utf-8")

            mod_files = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(topics_json),
                "VOD_INDEX_FILE": str(vod_jsonl),
                "JOBS_FILE": str(jobs_json),
            })
            mod_files.INDEX.refresh_if_needed()
            res_files = mod_files.INDEX.search("legacy")
            self.assertEqual(res_files["schema_version"], 1)
            self.assertEqual(res_files["source"], "files")
            self.assertEqual(res_files["count"], 1)
            self.assertEqual(res_files["results"][0]["vods"][0]["title"], "Legacy VOD")

            # 2. SQLite Read-Only-Modus
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@SqliteStreamer": 55}})
            db.append_vod_index({
                "topic_id": 55,
                "message_id": 301,
                "title": "SQLite VOD",
                "finished_at": "2026-02-01T00:00:00+00:00",
            })
            db.close()

            mod_sql = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing_topics.json"),
                "VOD_INDEX_FILE": str(base / "missing_vod.jsonl"),
                "JOBS_FILE": str(base / "missing_jobs.json"),
            })
            mod_sql.INDEX.refresh_if_needed()
            res_sql = mod_sql.INDEX.search("sqlite")
            self.assertEqual(res_sql["schema_version"], 1)
            self.assertEqual(res_sql["source"], "sqlite")
            self.assertEqual(res_sql["count"], 1)
            self.assertEqual(res_sql["results"][0]["topic_id"], 55)
            self.assertEqual(res_sql["results"][0]["vods"][0]["title"], "SQLite VOD")


if __name__ == "__main__":
    unittest.main()
