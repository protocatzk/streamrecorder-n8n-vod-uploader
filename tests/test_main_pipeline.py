import json
import os
import stat
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_helpers import FakeRequest, load_isolated_main


class MainPipelineTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.main, self._tmpdir = load_isolated_main()
        self.state_dir = self.main.STATE_DIR
        self.main.state.configure_persistence(self.state_dir)
        # /tmp kann in CI/Dev ein kleines tmpfs (<5 GiB) sein; Disk-Guard hat eigene Tests.
        self.main.DISK_MIN_FREE_GB = 0

    def tearDown(self) -> None:
        self._tmpdir.cleanup()

    def test_internal_api_auth_checks(self) -> None:
        # Wenn INTERNAL_API_TOKEN leer ist, bleiben interne Routen kompatibel.
        with mock.patch.object(self.main, "INTERNAL_API_TOKEN", None):
            self.assertTrue(self.main.is_internal_authorized(FakeRequest(path="/upload")))
            # Dashboard-Prefix verlangt TROTZDEM eine gültige Session.
            self.assertIsNotNone(self.main.check_rss_auth(FakeRequest(path="/voduploader/rss/check")))
            self.assertEqual(self.main.check_rss_auth(FakeRequest(path="/voduploader/rss/check")).status, 401)
            self.assertIsNone(self.main.check_rss_auth(FakeRequest(path="/rss/check")))

        with mock.patch.object(self.main, "INTERNAL_API_TOKEN", "s3cr3t-token"):
            self.assertFalse(self.main.is_internal_authorized(FakeRequest(path="/upload")))
            self.assertFalse(
                self.main.is_internal_authorized(FakeRequest(path="/upload", headers={"X-API-Token": "wrong"}))
            )
            self.assertTrue(
                self.main.is_internal_authorized(
                    FakeRequest(path="/upload", headers={"X-API-Token": "s3cr3t-token"})
                )
            )
            self.assertTrue(
                self.main.is_internal_authorized(
                    FakeRequest(path="/upload", headers={"Authorization": "Bearer s3cr3t-token"})
                )
            )
            self.assertEqual(self.main.check_rss_auth(FakeRequest(path="/rss/status")).status, 401)

    async def test_handle_upload_distinguishes_running_vs_already_done(self) -> None:
        payload = {"source": "streamrecorder", "recording_id": "dup-1", "download_url": "https://example.invalid/x.mp4"}
        key = self.main.JOB_STORE.key_for(payload)

        with mock.patch.object(self.main, "INTERNAL_API_TOKEN", "tok"):
            unauth = await self.main.handle_upload(FakeRequest(payload=payload, path="/upload"))
            self.assertEqual(unauth.status, 401)

            self.main.state.job_running.add(key)
            resp_running = await self.main.handle_upload(
                FakeRequest(payload=payload, path="/upload", headers={"X-API-Token": "tok"})
            )
            self.assertEqual(resp_running.status, 202)
            self.assertEqual(resp_running.body["status"], "duplicate")
            self.assertEqual(resp_running.body["reason"], "running")
            self.main.state.job_running.discard(key)

            self.main.JOB_STORE._done[key] = time.time()
            resp_done = await self.main.handle_upload(
                FakeRequest(payload=payload, path="/upload", headers={"X-API-Token": "tok"})
            )
            self.assertEqual(resp_done.status, 202)
            self.assertEqual(resp_done.body["status"], "duplicate")
            self.assertEqual(resp_done.body["reason"], "already_done")

    async def test_persistent_sessions_and_cancelled_jobs_survive_restart(self) -> None:
        now = time.time()
        self.main.state.active_sessions = {
            "valid-sid": {"user": "@tester", "expires_at": now + 3600},
            "expired-sid": {"user": "@old", "expires_at": now - 10},
        }
        await self.main.state.asave_sessions()

        # Restriktive Rechte auf sessions.json (0600)
        mode = stat.S_IMODE(os.stat(self.main.state.sessions_file).st_mode)
        self.assertEqual(mode, 0o600)

        self.main.state.cancelled_jobs = {
            "recent-cancel": now,
            "expired-cancel": now - (self.main.CANCELLED_MARKER_TTL + 60),
        }
        await self.main.state.asave_cancelled_jobs()

        # Neustart simulieren: neue BotState-Instanz lädt denselben Temp-STATE_DIR.
        restarted = self.main.BotState()
        restarted.configure_persistence(self.state_dir)

        self.assertIn("valid-sid", restarted.active_sessions)
        self.assertNotIn("expired-sid", restarted.active_sessions)
        self.assertIn("recent-cancel", restarted.cancelled_jobs)
        self.assertNotIn("expired-cancel", restarted.cancelled_jobs)

    async def test_session_max_lifetime_24h_enforced(self) -> None:
        self.assertEqual(self.main.MAX_DASHBOARD_SESSION_TTL_SECONDS, 86400)
        self.assertLessEqual(self.main.DASHBOARD_SESSION_TTL_SECONDS, 86400)

        # Neuer Login via handle_auth_check setzt max. 24h TTL + Cookie max_age
        self.main.state.pending_auth["tok-1"] = {
            "status": "approved",
            "created_at": time.time(),
            "user": "@tester",
        }
        resp = await self.main.handle_auth_check(FakeRequest(path="/voduploader/api/auth/check", query={"token": "tok-1"}))
        self.assertEqual(resp.body["status"], "approved")
        sid, cookie_opts = resp.cookies["vod_session"]
        self.assertEqual(cookie_opts["max_age"], 86400)
        sess = self.main.state.active_sessions[sid]
        self.assertLessEqual(sess["expires_at"] - sess["created_at"], 86400)

        # Session älter als 24h wird abgewiesen/entfernt, auch wenn expires_at weit in der Zukunft liegt
        now = time.time()
        self.main.state.active_sessions["too-old"] = {
            "user": "@old",
            "created_at": now - 86405,
            "expires_at": now + 86400 * 30,
        }
        self.main.state.active_sessions["legacy-30d"] = {
            "user": "@legacy",
            "expires_at": now + 86400 * 30,
        }
        self.main.state._prune_sessions()
        self.assertNotIn("too-old", self.main.state.active_sessions)
        self.assertIn("legacy-30d", self.main.state.active_sessions)
        self.assertLessEqual(self.main.state.active_sessions["legacy-30d"]["expires_at"], now + 86400.5)

        # Auch get_authed_session erzwingt die 24h-Grenze direkt beim Request
        self.main.state.active_sessions["runtime-old"] = {
            "user": "@old",
            "created_at": now - 86401,
            "expires_at": now + 3600,
        }
        self.assertIsNone(
            self.main.get_authed_session(FakeRequest(cookies={"vod_session": "runtime-old"}))
        )
        self.assertNotIn("runtime-old", self.main.state.active_sessions)

    async def test_process_job_forward_failure_marks_failed_and_resume_finishes(self) -> None:
        payload = {
            "source": "streamrecorder",
            "recording_id": "fwd-1",
            "download_url": "https://example.invalid/stream.mp4",
            "streamer": "TestStreamer",
            "title": "Test Title",
            "chat_id": "-1001111111111",
            "forum_chat_id": "-1002222222222",
        }
        key = self.main.JOB_STORE.key_for(payload)

        fake_client = SimpleNamespace()
        async def _fake_download(url, output_path, **kw):
            with open(output_path, "wb") as fh:
                fh.write(b"fake-video-bytes")

        async def _fake_fast_upload(**kw):
            return object()

        async def _fake_send_file(**kw):
            return SimpleNamespace(id=501)

        fake_client.send_file = _fake_send_file
        self.main.state.telegram_client = fake_client

        # 1. Lauf: Download & Upload klappen, Forum-Weiterleitung schlägt fehl.
        with (
            mock.patch.object(self.main, "download_file", _fake_download),
            mock.patch.object(self.main, "get_video_metadata", mock.AsyncMock(return_value={"duration": 10, "width": 1280, "height": 720})),
            mock.patch.object(self.main, "fast_upload_file", _fake_fast_upload),
            mock.patch.object(self.main.topic_manager, "get_or_create_topic", mock.AsyncMock(return_value=77)),
            mock.patch.object(self.main.topic_manager, "forward_messages_to_topic", mock.AsyncMock(side_effect=RuntimeError("forum down"))),
        ):
            res, status = await self.main.process_job(payload, job_key=key)

        self.assertEqual(status, 500)
        self.assertIn("forum down", res["error"])
        self.assertFalse(self.main.JOB_STORE.is_done(key))
        saved = self.main.JOB_STORE.get(key)
        self.assertEqual(saved["status"], "failed")
        self.assertEqual(saved["uploaded_message_ids"], [501])
        self.assertEqual(saved["parts"][0]["message_id"], 501)
        self.assertTrue(os.path.exists(saved["video_path"]))

        # 2. Lauf (Retry): Download und Upload MÜSSEN übersprungen werden, nur Forwarding läuft.
        dl_mock = mock.AsyncMock(side_effect=AssertionError("Download sollte übersprungen werden"))
        up_mock = mock.AsyncMock(side_effect=AssertionError("Upload sollte übersprungen werden"))
        with (
            mock.patch.object(self.main, "download_file", dl_mock),
            mock.patch.object(self.main, "fast_upload_file", up_mock),
            mock.patch.object(self.main.topic_manager, "get_or_create_topic", mock.AsyncMock(return_value=77)),
            mock.patch.object(self.main.topic_manager, "forward_messages_to_topic", mock.AsyncMock(return_value=[901])),
        ):
            res2, status2 = await self.main.process_job(payload, job_key=key)

        self.assertEqual(status2, 200)
        self.assertEqual(res2["status"], "success")
        self.assertEqual(res2["forwarded_message_ids"], [901])
        self.assertTrue(self.main.JOB_STORE.is_done(key))
        dl_mock.assert_not_called()
        up_mock.assert_not_called()

        with open(self.main.JOB_STORE.vod_index_file, "r", encoding="utf-8") as fh:
            rows = [json.loads(line) for line in fh if line.strip()]
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["message_id"], 901)

    async def test_resume_pending_jobs_skips_persisted_cancelled_job(self) -> None:
        key = "streamrecorder:cancelled-before-restart"
        await self.main.JOB_STORE.acreate(key, {"download_url": "https://example.invalid/c.mp4"}, "cancelled-1")
        self.main.remember_cancelled(key)

        # Neuer BotState lädt den Marker vom Dateisystem.
        self.main.state.cancelled_jobs.clear()
        self.main.state.load_persistent_state()

        process_mock = mock.AsyncMock()
        with (
            mock.patch.object(self.main.asyncio, "sleep", mock.AsyncMock()),
            mock.patch.object(self.main, "process_job", process_mock),
        ):
            await self.main.resume_pending_jobs()

        process_mock.assert_not_called()

    async def test_handle_upload_async_202_and_status_endpoint(self) -> None:
        payload = {
            "source": "streamrecorder",
            "recording_id": "async-job-1",
            "download_url": "https://example.invalid/async.mp4",
        }
        key = self.main.JOB_STORE.key_for(payload)
        self.main.state.job_wakeup = __import__("asyncio").Event()

        with mock.patch.object(self.main, "INTERNAL_API_TOKEN", "tok"):
            resp = await self.main.handle_upload(
                FakeRequest(payload=payload, path="/upload", headers={"X-API-Token": "tok"})
            )
            self.assertEqual(resp.status, 202)
            self.assertEqual(resp.body["status"], "accepted")
            self.assertEqual(resp.body["key"], key)
            self.assertTrue(self.main.state.job_wakeup.is_set())

            # Erneuter Request waehrend Job noch queued ist -> duplicate/queued
            dup = await self.main.handle_upload(
                FakeRequest(payload=payload, path="/upload", headers={"X-API-Token": "tok"})
            )
            self.assertEqual(dup.status, 202)
            self.assertEqual(dup.body["status"], "duplicate")
            self.assertEqual(dup.body["reason"], "queued")

            # Status-Endpunkt liefert queued + Auth-Schutz
            unauth = await self.main.handle_job_status(
                FakeRequest(path="/jobs/status", query={"key": key})
            )
            self.assertEqual(unauth.status, 401)
            status_resp = await self.main.handle_job_status(
                FakeRequest(path="/jobs/status", query={"key": key}, headers={"X-API-Token": "tok"})
            )
            self.assertEqual(status_resp.status, 200)
            self.assertEqual(status_resp.body["status"], "queued")
            self.assertEqual(status_resp.body["job_id"], "async-job-1")

            # Nach Abschluss meldet Status-Endpunkt done
            await self.main.JOB_STORE.acomplete(key, remember=True)
            done_resp = await self.main.handle_job_status(
                FakeRequest(path="/jobs/status", query={"key": key}, headers={"X-API-Token": "tok"})
            )
            self.assertEqual(done_resp.status, 200)
            self.assertEqual(done_resp.body["status"], "done")

    async def test_security_hardening_cookie_endpoint_auth_ratelimit_and_csrf(self) -> None:
        # 1. /cookies/streamrecorder lehnt ohne INTERNAL_API_TOKEN immer ab (fail-closed)
        with mock.patch.object(self.main, "INTERNAL_API_TOKEN", None):
            resp = await self.main.handle_streamrecorder_cookie(
                FakeRequest(path="/cookies/streamrecorder", query={"account": "ripperchieff"})
            )
            self.assertEqual(resp.status, 401)

        # 2. /voduploader/api/auth/request limitiert pro IP
        self.main.state.auth_rate_limit.clear()
        for _ in range(self.main.AUTH_RATE_LIMIT_MAX_REQUESTS):
            r = await self.main.handle_auth_request(
                FakeRequest(path="/voduploader/api/auth/request", method="POST", remote="10.0.0.5")
            )
            self.assertEqual(r.status, 200)
        blocked = await self.main.handle_auth_request(
            FakeRequest(path="/voduploader/api/auth/request", method="POST", remote="10.0.0.5")
        )
        self.assertEqual(blocked.status, 429)

        # 3. Middleware blockiert Cross-Origin-POST mit Session-Cookie & setzt Security-Header
        async def _ok_handler(req):
            return self.main.web.json_response({"ok": True})

        csrf_req = FakeRequest(
            path="/voduploader/api/jobs/cancel",
            method="POST",
            cookies={"vod_session": "sid"},
            headers={"Origin": "https://evil.example", "Host": "dash.example"},
        )
        csrf_resp = await self.main._static_no_cache_middleware(csrf_req, _ok_handler)
        self.assertEqual(csrf_resp.status, 403)

        ok_req = FakeRequest(
            path="/voduploader/api/jobs/cancel",
            method="POST",
            cookies={"vod_session": "sid"},
            headers={"Origin": "https://dash.example", "Host": "dash.example"},
        )
        ok_resp = await self.main._static_no_cache_middleware(ok_req, _ok_handler)
        self.assertEqual(ok_resp.status, 200)
        self.assertEqual(ok_resp.headers.get("X-Content-Type-Options"), "nosniff")
        self.assertEqual(ok_resp.headers.get("X-Frame-Options"), "DENY")
        self.assertEqual(ok_resp.headers.get("Referrer-Policy"), "same-origin")

    async def test_split_recovery_switches_method_and_cleans_bad_parts(self):
        import media_utils

        with tempfile.TemporaryDirectory() as td:
            source = Path(td, "source.mp4")
            source.write_bytes(b"x" * 300)

            async def bad_segments(fp, pattern, *args, count=4, **kwargs):
                paths = [pattern % i for i in range(count)]
                for path in paths:
                    Path(path).write_bytes(b"x" * 100)
                return paths

            async def good_chunks(fp, pattern, *args, **kwargs):
                self.assertFalse(Path(pattern % 3).exists())
                return await bad_segments(fp, pattern, count=3)

            with (
                mock.patch.object(media_utils, "get_video_duration", return_value=30),
                mock.patch.object(media_utils, "run_ffmpeg_segment", side_effect=bad_segments) as first,
                mock.patch.object(media_utils, "run_ffmpeg_chunked_split", side_effect=good_chunks) as second,
            ):
                paths = await self.main.split_with_recovery(
                    str(source), td, "retry", 30, lambda: None, 120, 100,
                )
            first.assert_awaited_once()
            second.assert_awaited_once()
            self.assertEqual(len(paths), 3)
            self.assertTrue(source.exists())

    async def test_split_failure_keeps_original_and_reports_three_attempts(self):
        payload = dict(source="streamrecorder", recording_id="bad-split", streamer="Test",
                       title="Split", download_url="https://example.invalid/video.mp4")
        key = self.main.JOB_STORE.key_for(payload)
        rec = await self.main.JOB_STORE.acreate(key, payload, "bad-split")
        directory = Path(rec["job_dir"])
        source = directory / "stream_bad-split.mp4"
        source.write_bytes(b"x" * 300)
        await self.main.JOB_STORE.aupdate(key, downloaded=True, downloaded_size=300,
                                          video_path=str(source), stage="splitting")
        self.main.state.telegram_client = SimpleNamespace()

        async def broken(*args, **kwargs):
            step = directory / "split_step_1"
            step.mkdir()
            (step / "part_000.mp4").write_bytes(b"bad")
            raise RuntimeError("FFmpeg-Fehler")

        with (
            mock.patch.object(self.main, "get_split_limits", return_value=(120, 100)),
            mock.patch.object(self.main, "get_video_duration", return_value=30),
            mock.patch.object(self.main, "split_video_to_parts", side_effect=broken) as split,
        ):
            result, status = await self.main.process_job(payload, job_key=key)
        self.assertEqual(status, 500)
        self.assertIn("nach 3 Versuchen", result["error"])
        self.assertEqual([call.kwargs["attempt"] for call in split.await_args_list], [1, 2, 3])
        self.assertEqual(self.main.JOB_STORE.get(key)["status"], "failed")
        self.assertEqual(source.read_bytes(), b"x" * 300)
        self.assertFalse((directory / "split_step_1").exists())

    def test_upload_guard_rejects_extra_parts_before_telegram(self) -> None:
        validate = self.main.validate_upload_parts
        parts = [{"path": f"part_{i}.mp4"} for i in range(66)]
        with self.assertRaisesRegex(RuntimeError, "66 Videoteile"):
            validate(parts, 300, 100, 120)
        with mock.patch("os.path.getsize", return_value=100):
            validate(parts[:3], 300, 100, 120)
            with self.assertRaisesRegex(RuntimeError, "15 %"):
                validate(parts[:4], 300, 100, 120)
            with self.assertRaisesRegex(RuntimeError, "doppelte"):
                validate(parts[:1] * 3, 300, 100, 120)

    async def test_ffmpeg_segment_large_file_flags_tail_error_and_empty_part_cleanup(self) -> None:
        import media_utils

        captured_cmds = []

        class _FakeStderr:
            def __init__(self, lines):
                self._lines = list(lines)

            async def readline(self):
                return self._lines.pop(0) if self._lines else b""

        class _FakeProc:
            def __init__(self, rc, stderr_lines):
                self.returncode = rc
                self.stderr = _FakeStderr(stderr_lines)

            async def wait(self):
                return self.returncode

            def kill(self):
                self.returncode = -9

        # 1. Erfolgsfall: prueft Flags & entfernt 0-Byte-Segment
        with tempfile.TemporaryDirectory(prefix="ffmpeg_seg_test_") as td:
            out_pat = os.path.join(td, "part_%03d.mp4")

            async def _fake_exec_ok(*cmd, **kw):
                captured_cmds.append(list(cmd))
                Path(os.path.join(td, "part_000.mp4")).write_bytes(b"video-data")
                Path(os.path.join(td, "part_001.mp4")).write_bytes(b"")
                return _FakeProc(0, [b"warning line\n"])

            with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec_ok):
                parts = await media_utils.run_ffmpeg_segment(
                    os.path.join(td, "big.mp4"), out_pat, 1800.0, "job-8gb"
                )
            self.assertEqual(len(parts), 1)
            self.assertTrue(parts[0].endswith("part_000.mp4"))
            self.assertFalse(os.path.exists(os.path.join(td, "part_001.mp4")))
            cmd = captured_cmds[0]
            self.assertIn("0:v:0", cmd)
            self.assertIn("0:a?", cmd)
            self.assertIn("-sn", cmd)
            self.assertIn("-dn", cmd)
            self.assertIn("-max_muxing_queue_size", cmd)
            self.assertIn("1024", cmd)
            self.assertIn("-avoid_negative_ts", cmd)
            self.assertIn("+genpts+discardcorrupt", cmd)

            # 1b. Speicherschonender Chunk-Split (auch nach EOF liefert FFmpeg Daten)
            chunk_cmds = []

            async def _fake_chunk_exec(*c, **kw):
                chunk_cmds.append(list(c))
                Path(c[-1]).write_bytes(b"x" * (70 * 1024))
                return _FakeProc(0, [])

            with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_chunk_exec):
                c_parts = await media_utils.run_ffmpeg_chunked_split(
                    os.path.join(td, "big8gb.mp4"),
                    os.path.join(td, "chunk_%03d.mp4"),
                    1800.0,
                    5400.0,
                    "job-8gb-chunk",
                )
            self.assertEqual(len(c_parts), 3)
            self.assertIn("-ss", chunk_cmds[0])
            self.assertIn("-t", chunk_cmds[0])
            self.assertNotIn("-t", chunk_cmds[2])
            self.assertEqual(len(chunk_cmds), 3)

            # 1c. Loop-Schutz: Wenn ein Split keinen echten Fortschritt macht (Teil == Eingabegroesse),
            # darf split_video_to_parts nicht endlos loopen.
            big_in = os.path.join(td, "stuck.mp4")
            Path(big_in).write_bytes(b"z" * (200 * 1024))
            calls = {"n": 0}

            async def _fake_no_progress(fp, out_pat, seg_t, job_id, **kw):
                calls["n"] += 1
                p0 = out_pat.replace("%03d", "000")
                p1 = out_pat.replace("%03d", "001")
                Path(p0).write_bytes(b"a" * 1024)
                Path(p1).write_bytes(b"z" * (200 * 1024))  # Genauso gross wie Eingabe!
                return [p0, p1]

            with (
                mock.patch.object(media_utils, "get_video_duration", new=mock.AsyncMock(return_value=7200.0)),
                mock.patch.object(media_utils, "run_ffmpeg_segment", side_effect=_fake_no_progress),
            ):
                with self.assertRaisesRegex(RuntimeError, "ohne Fortschritt"):
                    await media_utils.split_video_to_parts(
                        big_in,
                        td,
                        "job-no-loop",
                        threshold_bytes=100 * 1024,
                        target_bytes=80 * 1024,
                    )
            self.assertLessEqual(calls["n"], 4)

            # 2. Fehlerfall: Fehlermeldung zeigt das Ende (nicht das Banner am Anfang)
            many_lines = [f"noise line {i}\n".encode() for i in range(250)] + [b"ACTUAL_ROOT_CAUSE_ERROR\n"]

            async def _fake_exec_fail(*cmd, **kw):
                return _FakeProc(1, many_lines)

            with mock.patch("asyncio.create_subprocess_exec", side_effect=_fake_exec_fail):
                with self.assertRaises(Exception) as ctx:
                    await media_utils.run_ffmpeg_segment(
                        os.path.join(td, "big.mp4"), out_pat, 1800.0, "job-8gb-err"
                    )
            self.assertIn("ACTUAL_ROOT_CAUSE_ERROR", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
