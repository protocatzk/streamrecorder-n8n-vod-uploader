import asyncio
import json
import os
import stat
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest import mock

from tests.test_helpers import FakeRequest, install_dependency_stubs, load_isolated_main

install_dependency_stubs()

from cookie_manager import CookieManager, parse_and_normalize_cookies  # noqa: E402
from settings_store import SettingsStore  # noqa: E402
from state_db import StateDB  # noqa: E402
from telegram_reports import check_disk_space, get_disk_usage_info  # noqa: E402


class DiskGuardAndRetryTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.main, self._tmpdir = load_isolated_main()
        self.main.state.configure_persistence(self.main.STATE_DIR)
        self.main.state.active_sessions["sid-ok"] = {
            "user": "@tester",
            "created_at": time.time(),
            "expires_at": time.time() + 3600,
        }
        self.cookies = {"vod_session": "sid-ok"}

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_check_disk_space_download_vs_split(self) -> None:
        fake_usage = SimpleNamespace(total=100 * 1024 ** 3, used=90 * 1024 ** 3, free=10 * 1024 ** 3)
        with mock.patch("telegram_reports.shutil.disk_usage", return_value=fake_usage):
            # Download 3 GiB with min 5 GiB & factor 2.0 -> needs 5 + 6 = 11 GiB -> blocked
            dl_res = check_disk_space(
                self.main.STATE_DIR,
                expected_bytes=3 * 1024 ** 3,
                min_free_gb=5,
                size_factor=2.0,
                stage="download",
            )
            self.assertFalse(dl_res["ok"])
            self.assertEqual(dl_res["required_gb"], 11.0)
            self.assertEqual(dl_res["free_gb"], 10.0)

            # Split 3 GiB with min 5 GiB & factor 2.0 -> effective 1.5x -> needs 5 + 4.5 = 9.5 GiB -> ok
            sp_res = check_disk_space(
                self.main.STATE_DIR,
                expected_bytes=3 * 1024 ** 3,
                min_free_gb=5,
                size_factor=2.0,
                stage="split",
            )
            self.assertTrue(sp_res["ok"])
            self.assertEqual(sp_res["required_gb"], 9.5)

            health_info = get_disk_usage_info(self.main.STATE_DIR, min_free_gb=12)
            self.assertTrue(health_info["low"])

    async def test_process_job_pauses_on_low_disk_before_download_and_alerts(self) -> None:
        payload = {
            "source": "streamrecorder",
            "recording_id": "disk-dl-1",
            "streamer": "TestStreamer",
            "title": "Huge Stream",
            "filesize_mb": 4096,
            "download_url": "https://example.invalid/huge.mp4",
        }
        low_usage = SimpleNamespace(total=50 * 1024 ** 3, used=48 * 1024 ** 3, free=2 * 1024 ** 3)
        with (
            mock.patch("telegram_reports.shutil.disk_usage", return_value=low_usage),
            mock.patch.object(self.main, "send_cookie_alert", new=mock.AsyncMock(return_value=True)) as mock_alert,
            mock.patch.object(self.main, "download_file", new=mock.AsyncMock()) as mock_dl,
        ):
            res, status = await self.main.process_job(payload)

        self.assertEqual(status, 200)
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["reason"], "disk_low")
        mock_dl.assert_not_called()
        mock_alert.assert_awaited_once()
        key = self.main.JOB_STORE.key_for(payload)
        rec = self.main.JOB_STORE.get(key)
        self.assertEqual(rec["status"], "paused")
        self.assertEqual(rec["stage"], "disk_low")

    async def test_process_job_pauses_before_split_and_preserves_download(self) -> None:
        payload = {
            "source": "streamrecorder",
            "recording_id": "disk-sp-1",
            "streamer": "TestStreamer",
            "title": "Split Stream",
            "download_url": "https://example.invalid/big.mp4",
        }
        key = self.main.JOB_STORE.key_for(payload)
        rec = await self.main.JOB_STORE.acreate(key, payload, "disk-sp-1")
        video_path = os.path.join(rec["job_dir"], "stream_disk-sp-1.mp4")
        with open(video_path, "wb") as fh:
            fh.write(b"0" * 2048)
        await self.main.JOB_STORE.aupdate(
            key,
            downloaded=True,
            downloaded_size=2048,
            video_path=video_path,
            stage="splitting",
        )
        self.main.state.telegram_client = SimpleNamespace()
        low_usage = SimpleNamespace(total=50 * 1024 ** 3, used=49 * 1024 ** 3, free=1 * 1024 ** 3)
        with (
            mock.patch.object(self.main, "get_split_limits", return_value=(1024, 512)),
            mock.patch("telegram_reports.shutil.disk_usage", return_value=low_usage),
            mock.patch.object(self.main, "send_cookie_alert", new=mock.AsyncMock(return_value=True)) as mock_alert,
            mock.patch.object(self.main, "split_video_to_parts", new=mock.AsyncMock()) as mock_split,
        ):
            res, status = await self.main.process_job(payload, job_key=key)

        self.assertEqual(status, 200)
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["reason"], "disk_low")
        mock_split.assert_not_called()
        mock_alert.assert_awaited_once()
        self.assertTrue(os.path.exists(video_path))
        updated = self.main.JOB_STORE.get(key)
        self.assertEqual(updated["status"], "paused")
        self.assertTrue(updated["downloaded"])

    async def test_health_exposes_disk_usage(self) -> None:
        resp = await self.main.handle_health(FakeRequest(path="/health"))
        self.assertEqual(resp.status, 200)
        self.assertIn("disk", resp.body)
        self.assertIn("free_gb", resp.body["disk"])
        self.assertIn("low", resp.body["disk"])

    async def test_job_retry_endpoint_preserves_progress_and_strips_secrets(self) -> None:
        payload = {
            "source": "streamrecorder",
            "account": "ripperchieff",
            "recording_id": "retry-1",
            "streamer": "Alice",
            "title": "Forward Failed VOD",
            "cookie": "super_secret_cookie=xyz",
        }
        key = self.main.JOB_STORE.key_for(payload)
        await self.main.JOB_STORE.acreate(key, payload, "retry-1")
        await self.main.JOB_STORE.aupdate(
            key,
            status="failed",
            stage="uploading",
            downloaded=True,
            uploaded_message_ids=[101],
            error="forum down",
        )
        self.main.state.cancelled_jobs[key] = time.time()
        self.main.state.job_wakeup = asyncio.Event()

        # List strips secret cookie
        public_jobs = self.main.JOB_STORE.list_public_jobs()
        self.assertEqual(len(public_jobs), 1)
        self.assertNotIn("cookie", public_jobs[0])
        self.assertNotIn("super_secret_cookie", json.dumps(public_jobs))
        self.assertEqual(public_jobs[0]["uploaded_parts"], 1)

        # Unauthorized -> 401
        unauth = await self.main.handle_job_retry(FakeRequest(payload={"key": key}))
        self.assertEqual(unauth.status, 401)

        # Running -> 409
        self.main.state.job_running.add(key)
        busy = await self.main.handle_job_retry(FakeRequest(cookies=self.cookies, payload={"key": key}))
        self.assertEqual(busy.status, 409)
        self.main.state.job_running.discard(key)

        # Unknown -> 404
        missing = await self.main.handle_job_retry(FakeRequest(cookies=self.cookies, payload={"key": "does-not-exist"}))
        self.assertEqual(missing.status, 404)

        # Valid retry -> re-queues, preserves progress, clears cancel marker, wakes worker
        ok = await self.main.handle_job_retry(FakeRequest(cookies=self.cookies, payload={"key": key}))
        self.assertEqual(ok.status, 200)
        self.assertTrue(self.main.state.job_wakeup.is_set())
        self.assertNotIn(key, self.main.state.cancelled_jobs)
        rec = self.main.JOB_STORE.get(key)
        self.assertEqual(rec["status"], "queued")
        self.assertEqual(rec["stage"], "uploading")
        self.assertTrue(rec["downloaded"])
        self.assertEqual(rec["uploaded_message_ids"], [101])
        self.assertIsNone(rec["error"])


class CookieManagerAndSettingsTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_and_normalize_formats_and_validation(self) -> None:
        future_exp = int(time.time()) + 7 * 86400
        netscape = (
            "# Netscape HTTP Cookie File\n"
            f"#HttpOnly_.streamrecorder.io\tTRUE\t/\tTRUE\t{future_exp}\tsession\tabc123\n"
            f".other.example\tTRUE\t/\tTRUE\t{future_exp}\tfoo\tbar\n"
        )
        normalized, meta = parse_and_normalize_cookies(netscape, "streamrecorder.io")
        self.assertEqual(meta["format"], "netscape")
        self.assertEqual(meta["cookie_count"], 2)
        self.assertEqual(meta["matching_domain_count"], 1)
        self.assertFalse(meta["all_expired"])
        self.assertIn("#HttpOnly_.streamrecorder.io", normalized)
        self.assertNotIn("abc123", json.dumps(meta))

        # Raw Cookie header
        header_norm, header_meta = parse_and_normalize_cookies("Cookie: sid=secret1; csrf=xyz", "notube.cc")
        self.assertEqual(header_meta["format"], "header")
        self.assertEqual(header_meta["matching_domain_count"], 2)
        self.assertIn(".notube.cc\tTRUE\t/\tTRUE\t0\tsid\tsecret1", header_norm)

        # JSON export
        json_raw = json.dumps([
            {"domain": ".streamrecorder.io", "name": "auth", "value": "tok", "secure": True, "expirationDate": future_exp}
        ])
        json_norm, json_meta = parse_and_normalize_cookies(json_raw, "streamrecorder.io")
        self.assertEqual(json_meta["format"], "json")
        self.assertEqual(json_meta["matching_domain_count"], 1)
        self.assertIn("\tauth\ttok", json_norm)

        # Rejections
        with self.assertRaises(ValueError):
            parse_and_normalize_cookies("", "streamrecorder.io")
        with self.assertRaises(ValueError):
            parse_and_normalize_cookies(f".wrong.com\tTRUE\t/\tTRUE\t{future_exp}\ta\tb", "streamrecorder.io")
        with self.assertRaises(ValueError):
            parse_and_normalize_cookies(
                json.dumps([{"domain": ".streamrecorder.io", "name": "a", "value": "1\r\nb=2"}]),
                "streamrecorder.io",
            )
        with self.assertRaises(ValueError):
            parse_and_normalize_cookies(f".streamrecorder.io\tTRUE\t/\tTRUE\t{future_exp}\tbad\x00name\tval", "streamrecorder.io")

    def test_cookie_manager_permissions_persistence_and_lights(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_cookies_") as tmpdir:
            cookies_dir = os.path.join(tmpdir, "ytdlp")
            state_dir = os.path.join(tmpdir, "state")
            os.makedirs(cookies_dir, exist_ok=True)
            db = StateDB(os.path.join(state_dir, "state.db"))
            try:
                mgr = CookieManager(
                    cookies_dir=cookies_dir,
                    state_dir=state_dir,
                    notube_cookies_file=os.path.join(cookies_dir, "notube_cookies.txt"),
                    default_sr_cookie_files={"ripperchieff": "streamrecorder.io ripperchieff.txt"},
                    db=db,
                )
                future_exp = int(time.time()) + 10 * 86400
                mgr.save_cookie("ripperchieff", f".streamrecorder.io\tTRUE\t/\tTRUE\t{future_exp}\tsid\tsupersecret")

                saved_path, _ = mgr.resolve_path("ripperchieff")
                mode = stat.S_IMODE(os.stat(saved_path).st_mode)
                self.assertEqual(mode, 0o640)

                # Never leaks secret values in status()
                st_before = mgr.status()
                self.assertNotIn("supersecret", json.dumps(st_before))
                r_entry = next(e for e in st_before["accounts"] if e["account"] == "ripperchieff")
                self.assertEqual(r_entry["light"], "yellow")

                mgr.record_check_result("ripperchieff", ok=True, message="Gültig (5 Targets)")
                self.assertEqual(mgr.status_entry("ripperchieff")["light"], "green")

                # Add dynamic account & verify persistence across reload
                norm, meta = mgr.add_account("NewAcct_1", "session=hello")
                self.assertEqual(norm, "newacct_1")
                self.assertIsNotNone(meta)

                mgr2 = CookieManager(
                    cookies_dir=cookies_dir,
                    state_dir=state_dir,
                    notube_cookies_file=os.path.join(cookies_dir, "notube_cookies.txt"),
                    default_sr_cookie_files={"ripperchieff": "streamrecorder.io ripperchieff.txt"},
                    db=db,
                )
                self.assertIn("newacct_1", mgr2.sr_accounts)

                # Protect notube from removal
                with self.assertRaises(ValueError):
                    mgr2.remove_account("notube")

                removed_file = mgr2.remove_account("newacct_1", delete_file=True)
                self.assertTrue(removed_file)
                self.assertNotIn("newacct_1", mgr2.sr_accounts)
            finally:
                db.close()

    async def test_main_cookie_endpoints_and_extended_settings(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            cookies_dir = os.path.join(tmpdir.name, "ytdlp")
            os.makedirs(cookies_dir, exist_ok=True)
            main_mod.COOKIE_MANAGER.cookies_dir = cookies_dir
            main_mod.streamrecorder_poller.cookies_dir = cookies_dir
            main_mod.state.active_sessions["sid-ok"] = {
                "user": "@tester",
                "created_at": time.time(),
                "expires_at": time.time() + 3600,
            }
            cookies = {"vod_session": "sid-ok"}

            # Auth required
            self.assertEqual((await main_mod.handle_cookies_list(FakeRequest())).status, 401)
            self.assertEqual((await main_mod.handle_cookies_upload(FakeRequest(payload={"account": "ripperchieff", "content": "a=b"}))).status, 401)

            # Add dynamic account with live check stubbed
            with mock.patch.object(main_mod, "_run_live_cookie_check", new=mock.AsyncMock(return_value={"ok": True, "message": "Gültig (2 Targets)"})):
                add_resp = await main_mod.handle_cookies_account_add(
                    FakeRequest(cookies=cookies, payload={"account": "extra", "content": "sid=val1"})
                )
                self.assertEqual(add_resp.status, 201)
                self.assertIn("extra", main_mod.streamrecorder_poller.accounts)
                self.assertIn("extra", main_mod.STREAMRECORDER_COOKIE_FILES)

                up_resp = await main_mod.handle_cookies_upload(
                    FakeRequest(cookies=cookies, payload={"account": "extra", "content": "sid=val2"})
                )
                self.assertEqual(up_resp.status, 200)
                self.assertNotIn("val2", json.dumps(up_resp.body))

            del_resp = await main_mod.handle_cookies_account_delete(
                FakeRequest(cookies=cookies, payload={"account": "extra", "delete_file": True})
            )
            self.assertEqual(del_resp.status, 200)
            self.assertNotIn("extra", main_mod.streamrecorder_poller.accounts)

            # Extended runtime settings apply live
            patch_resp = await main_mod.handle_settings_update(
                FakeRequest(
                    cookies=cookies,
                    payload={
                        "values": {
                            "streamrecorder_enabled": True,
                            "rss_max_items_per_poll": 25,
                            "rss_retry_base_seconds": 600,
                            "rss_retry_max_delay_seconds": 7200,
                            "parallel_upload_workers": 5,
                            "download_inactivity_timeout": 240,
                            "upload_split_threshold_gb": "3.5",
                            "upload_target_part_gb": "3.0",
                            "disk_min_free_gb": 12,
                            "disk_size_factor": "2.5",
                        }
                    },
                )
            )
            self.assertEqual(patch_resp.status, 200)
            self.assertTrue(main_mod.streamrecorder_poller.enabled)
            main_mod.streamrecorder_poller.stop()
            self.assertEqual(main_mod.rss_archiver.max_items_per_poll, 25)
            self.assertEqual(main_mod.rss_archiver.retry_base_seconds, 600)
            self.assertEqual(main_mod.rss_archiver.retry_max_delay_seconds, 7200)
            self.assertEqual(main_mod.PARALLEL_WORKERS, 5)
            self.assertEqual(main_mod.DOWNLOAD_INACTIVITY_TIMEOUT, 240)
            self.assertEqual(main_mod.UPLOAD_SPLIT_THRESHOLD_GB_RAW, "3.5")
            self.assertEqual(main_mod.UPLOAD_TARGET_PART_GB_RAW, "3.0")
            self.assertEqual(main_mod.DISK_MIN_FREE_GB, 12)
            self.assertEqual(main_mod.DISK_SIZE_FACTOR, 2.5)

            # Invalid float override rejected cleanly
            bad = await main_mod.handle_settings_update(
                FakeRequest(cookies=cookies, payload={"values": {"upload_split_threshold_gb": "abc"}})
            )
            self.assertEqual(bad.status, 400)
        finally:
            tmpdir.cleanup()

    async def test_live_cookie_check_endpoint_streamrecorder_success(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            cookies_dir = os.path.join(tmpdir.name, "ytdlp")
            os.makedirs(cookies_dir, exist_ok=True)
            main_mod.COOKIE_MANAGER.cookies_dir = cookies_dir
            main_mod.streamrecorder_poller.cookies_dir = cookies_dir
            main_mod.COOKIE_MANAGER.save_cookie("ripperchieff", "session=valid")
            main_mod.state.active_sessions["sid-ok"] = {
                "user": "@tester",
                "created_at": time.time(),
                "expires_at": time.time() + 3600,
            }
            cookies = {"vod_session": "sid-ok"}

            class _FakeSession:
                def __init__(self, *args, **kwargs):
                    pass
                async def __aenter__(self):
                    return self
                async def __aexit__(self, *args):
                    return False

            fake_targets = [SimpleNamespace(target_id="1"), SimpleNamespace(target_id="2")]
            with (
                mock.patch.object(main_mod.aiohttp, "ClientTimeout", lambda **kw: kw),
                mock.patch.object(main_mod.aiohttp, "ClientSession", _FakeSession),
                mock.patch.object(main_mod.streamrecorder_poller, "_load_cookie", return_value="session=valid"),
                mock.patch.object(
                    main_mod.streamrecorder_poller,
                    "_fetch_targets",
                    new=mock.AsyncMock(return_value=fake_targets),
                ),
            ):
                resp = await main_mod.handle_cookies_check(
                    FakeRequest(cookies=cookies, payload={"account": "ripperchieff"})
                )

            self.assertEqual(resp.status, 200)
            res = resp.body["results"]["ripperchieff"]
            self.assertTrue(res["ok"])
            self.assertEqual(res["targets"], 2)
            entry = next(e for e in resp.body["cookies"]["accounts"] if e["account"] == "ripperchieff")
            self.assertEqual(entry["light"], "green")
            self.assertEqual(entry["check"]["targets"], 2)
        finally:
            tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
