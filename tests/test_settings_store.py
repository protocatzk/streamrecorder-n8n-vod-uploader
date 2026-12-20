import glob
import os
import tempfile
import time
import unittest
from pathlib import Path

from tests.test_helpers import FakeRequest, install_dependency_stubs, load_isolated_main

install_dependency_stubs()

from settings_store import SETTINGS_SCHEMA, SettingsStore  # noqa: E402
from state_db import StateDB  # noqa: E402


class SettingsStoreTests(unittest.IsolatedAsyncioTestCase):
    def test_validation_and_persistence_sqlite(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_settings_sql_") as tmpdir:
            db = StateDB(os.path.join(tmpdir, "state.db"))
            try:
                store = SettingsStore(
                    tmpdir,
                    db=db,
                    defaults={"topic_index_enabled": False, "topic_index_limit": 15},
                )
                self.assertFalse(store.get("topic_index_enabled"))
                self.assertEqual(store.get("topic_index_limit"), 15)

                # Invalid values raise ValueError
                with self.assertRaises(ValueError):
                    store.update({"topic_index_limit": 999})
                with self.assertRaises(ValueError):
                    store.update({"digest_interval": "yearly"})
                with self.assertRaises(ValueError):
                    store.update({"unknown_key": True})
                with self.assertRaises(ValueError):
                    store.update({"topic_index_limit": True})

                vals, changed = store.update({
                    "topic_index_enabled": True,
                    "topic_index_limit": "25",
                    "digest_chat_id": "-100123",
                })
                self.assertTrue(vals["topic_index_enabled"])
                self.assertEqual(vals["topic_index_limit"], 25)
                self.assertEqual(set(changed), {"topic_index_enabled", "topic_index_limit", "digest_chat_id"})

                # Reload from SQLite
                reloaded = SettingsStore(
                    tmpdir,
                    db=db,
                    defaults={"topic_index_enabled": False, "topic_index_limit": 15},
                )
                self.assertTrue(reloaded.get("topic_index_enabled"))
                self.assertEqual(reloaded.get("topic_index_limit"), 25)
                self.assertEqual(reloaded.get("digest_chat_id"), "-100123")

                payload = reloaded.api_payload()
                self.assertEqual(payload["backend"], "sqlite")
                self.assertEqual(len(payload["settings"]), len(SETTINGS_SCHEMA))
                by_key = {item["key"]: item for item in payload["settings"]}
                self.assertTrue(by_key["topic_index_enabled"]["overridden"])
                self.assertFalse(by_key["digest_enabled"]["overridden"])

                reloaded.reset_all()
                self.assertFalse(reloaded.get("topic_index_enabled"))
                self.assertEqual(reloaded.get("topic_index_limit"), 15)
            finally:
                db.close()

    def test_persistence_json_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_settings_json_") as tmpdir:
            s1 = SettingsStore(tmpdir, db=None, defaults={"digest_hour_utc": 8})
            s1.update({"digest_hour_utc": 20, "digest_interval": "weekly"})
            self.assertTrue(os.path.exists(s1.file_path))

            s2 = SettingsStore(tmpdir, db=None, defaults={"digest_hour_utc": 8})
            self.assertEqual(s2.get("digest_hour_utc"), 20)
            self.assertEqual(s2.get("digest_interval"), "weekly")

    async def test_main_settings_endpoints_and_live_apply(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            # Ohne Session -> 401
            unauth = await main_mod.handle_settings_get(FakeRequest(path="/voduploader/api/settings"))
            self.assertEqual(unauth.status, 401)

            # Session anlegen
            main_mod.state.active_sessions["sid-ok"] = {
                "user": "@tester",
                "created_at": time.time(),
                "expires_at": time.time() + 3600,
            }
            cookies = {"vod_session": "sid-ok"}

            get_resp = await main_mod.handle_settings_get(
                FakeRequest(path="/voduploader/api/settings", cookies=cookies)
            )
            self.assertEqual(get_resp.status, 200)
            self.assertEqual(get_resp.body["user"], "@tester")

            patch_resp = await main_mod.handle_settings_update(
                FakeRequest(
                    path="/voduploader/api/settings",
                    cookies=cookies,
                    payload={
                        "values": {
                            "topic_index_enabled": True,
                            "topic_index_limit": 20,
                            "digest_interval": "weekly",
                            "digest_hour_utc": 11,
                            "digest_weekday": "4",
                            "digest_chat_id": "-100555",
                            "rss_item_timeout_seconds": 3600,
                            "streamrecorder_shadow_mode": False,
                            "forward_drop_author": False,
                        }
                    },
                )
            )
            self.assertEqual(patch_resp.status, 200)
            self.assertTrue(main_mod.topic_index_manager.enabled)
            self.assertEqual(main_mod.topic_index_manager.limit, 20)
            self.assertEqual(main_mod.digest_scheduler.interval, "weekly")
            self.assertEqual(main_mod.digest_scheduler.hour_utc, 11)
            self.assertEqual(main_mod.digest_scheduler.weekday, 4)
            self.assertEqual(main_mod._get_digest_targets(), ["-100555"])
            self.assertEqual(main_mod.rss_archiver.item_timeout, 3600)
            self.assertFalse(main_mod.streamrecorder_poller.shadow_mode)
            self.assertFalse(main_mod.FORWARD_DROP_AUTHOR)

            # Reset auf Standards
            reset_resp = await main_mod.handle_settings_reset(
                FakeRequest(path="/voduploader/api/settings/reset", cookies=cookies)
            )
            self.assertEqual(reset_resp.status, 200)
            self.assertFalse(main_mod.topic_index_manager.enabled)
            self.assertEqual(main_mod.topic_index_manager.limit, 15)
            self.assertTrue(main_mod.FORWARD_DROP_AUTHOR)
        finally:
            tmpdir.cleanup()

    def test_all_vod_uploader_py_files_are_in_dockerfile(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        dockerfile = (repo_root / "vod-uploader" / "Dockerfile").read_text(encoding="utf-8")
        missing = [
            os.path.basename(p)
            for p in sorted(glob.glob(str(repo_root / "vod-uploader" / "*.py")))
            if os.path.basename(p) not in dockerfile
        ]
        self.assertEqual(missing, [], f"Fehlen im Dockerfile COPY: {missing}")


if __name__ == "__main__":
    unittest.main()
