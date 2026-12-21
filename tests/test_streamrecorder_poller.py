import os
import tempfile
import unittest
from unittest import mock

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

from streamrecorder_poller import (  # noqa: E402
    CookieExpiredError,
    StreamrecorderError,
    StreamrecorderPoller,
    TransientStreamrecorderError,
    extract_finished_videos,
    parse_targets_html,
)


SAMPLE_HTML = """
<div class="recordings-streamer-card" id="target-101" data-sr-target="Alice" data-sr-target-platform="tiktok"></div>
<div class="recordings-streamer-card" id="target-101" data-sr-target="AliceDup" data-sr-target-platform="tiktok"></div>
<div class="recordings-streamer-card" id="target-202" data-sr-target="Bob" data-sr-target-platform="twitch"></div>
"""


SAMPLE_API = {
    "data": [
        {
            "id": "rec-1",
            "status": "finished",
            "downloaded": "false",
            "target_name": "Alice",
            "targetid": "101",
            "streamtitle": "Morning Stream",
            "recorded_at": "2026-12-20T10:00:00",
            "duration_hr": "1:02:03",
            "target_platform": "tiktok",
            "token": "tok123",
            "sources": [
                {
                    "recordedfileid": "f-1",
                    "filesize": 10 * 1024 * 1024,
                    "resolution": "1080p",
                    "downloadlink": "https://streamrecorder.invalid/v1.mp4",
                    "deletiontime_hr": "2 days",
                }
            ],
        },
        {
            "id": "rec-already-dl",
            "status": "finished",
            "downloaded": "true",
            "sources": [{"downloadlink": "https://streamrecorder.invalid/v2.mp4"}],
        },
        {
            "id": "rec-recording",
            "status": "recording",
            "downloaded": "false",
            "sources": [{"downloadlink": "https://streamrecorder.invalid/v3.mp4"}],
        },
    ]
}


class StreamrecorderPollerTests(unittest.IsolatedAsyncioTestCase):
    def test_parse_targets_html(self) -> None:
        targets = parse_targets_html(SAMPLE_HTML)
        self.assertEqual(len(targets), 2)
        self.assertEqual(targets[0].target_id, "101")
        self.assertEqual(targets[0].target_name, "Alice")
        self.assertEqual(targets[1].platform, "twitch")

        with self.assertRaises(StreamrecorderError):
            parse_targets_html("")
        with self.assertRaises(CookieExpiredError):
            parse_targets_html("<html><form action='/_af/login'></form></html>")
        with self.assertRaises(StreamrecorderError):
            parse_targets_html("<html><body>layout changed</body></html>")

    def test_extract_finished_videos(self) -> None:
        videos = extract_finished_videos(SAMPLE_API, cookie="sid=abc", account="ripperchieff", chat_id="-1001")
        self.assertEqual(len(videos), 1)
        v = videos[0]
        self.assertEqual(v["recording_id"], "rec-1")
        self.assertEqual(v["streamer"], "Alice")
        self.assertEqual(v["filesize_mb"], 10)
        self.assertEqual(v["chat_id"], "-1001")
        self.assertEqual(v["cookie"], "sid=abc")
        self.assertEqual(v["player_url"], "https://streamrecorder.io/userrecordings/recording/tok123")

    async def test_transient_request_retries_but_cookie_error_does_not(self) -> None:
        poller = StreamrecorderPoller(on_item=mock.AsyncMock(), cookie_files={}, cookies_dir=".")
        request = mock.AsyncMock(side_effect=[TransientStreamrecorderError("HTTP 502"), {"data": []}])
        with mock.patch("streamrecorder_poller.asyncio.sleep", new_callable=mock.AsyncMock) as sleep:
            self.assertEqual(await poller._retry_request(request, "test"), {"data": []})
        self.assertEqual(request.await_count, 2)
        sleep.assert_awaited_once_with(5)
        request = mock.AsyncMock(side_effect=CookieExpiredError("HTTP 401"))
        with self.assertRaises(CookieExpiredError):
            await poller._retry_request(request, "test")
        self.assertEqual(request.await_count, 1)

    async def test_failed_target_does_not_block_next_target(self) -> None:
        alert = mock.AsyncMock()
        poller = StreamrecorderPoller(on_item=mock.AsyncMock(), on_cookie_alert=alert,
                                     cookie_files={"acc": "unused"}, cookies_dir=".")
        with (mock.patch.object(poller, "_load_cookie", return_value="sid=abc"),
              mock.patch.object(poller, "_fetch_targets", mock.AsyncMock(return_value=parse_targets_html(SAMPLE_HTML))),
              mock.patch.object(poller, "_fetch_recordings", mock.AsyncMock(side_effect=[
                  TransientStreamrecorderError("HTTP 502"), TransientStreamrecorderError("HTTP 502"),
                  TransientStreamrecorderError("HTTP 502"), SAMPLE_API])),
              mock.patch("streamrecorder_poller.asyncio.sleep", new_callable=mock.AsyncMock)):
            result = await poller._poll_account(None, "acc", set())
        self.assertFalse(result["ok"])
        self.assertIn("101", result["error"])
        self.assertEqual(result["found"], 1)
        alert.assert_awaited_once()

    async def test_shadow_mode_never_enqueues(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_sr_test_") as tmpdir:
            cookie_file = os.path.join(tmpdir, "acc.txt")
            with open(cookie_file, "w", encoding="utf-8") as fh:
                fh.write(".streamrecorder.io\tTRUE\t/\tTRUE\t0\tsession\txyz\n")

            on_item = mock.AsyncMock(return_value={"status": "accepted"})
            poller = StreamrecorderPoller(
                on_item=on_item,
                cookie_files={"acc1": "acc.txt"},
                cookies_dir=tmpdir,
                enabled=True,
                shadow_mode=True,
            )

            class _FakeSession:
                def __init__(self, **kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            with (
                mock.patch("streamrecorder_poller.aiohttp.ClientSession", _FakeSession),
                mock.patch.object(poller, "_fetch_targets", mock.AsyncMock(return_value=parse_targets_html(SAMPLE_HTML)[:1])),
                mock.patch.object(poller, "_fetch_recordings", mock.AsyncMock(return_value=SAMPLE_API)),
            ):
                summary = await poller.poll(trigger="manual")

            on_item.assert_not_called()
            self.assertEqual(summary["shadow"], 1)
            self.assertEqual(summary["enqueued"], 0)
            self.assertEqual(poller.status()["recent"][0]["status"], "shadow")

    async def test_live_mode_deduplicates_across_accounts_and_alerts_on_expired_cookie(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_sr_live_test_") as tmpdir:
            for name in ("a1.txt", "a2.txt"):
                with open(os.path.join(tmpdir, name), "w", encoding="utf-8") as fh:
                    fh.write(".streamrecorder.io\tTRUE\t/\tTRUE\t0\tsession\txyz\n")

            on_item = mock.AsyncMock(return_value={"status": "accepted"})
            on_alert = mock.AsyncMock(return_value=True)
            poller = StreamrecorderPoller(
                on_item=on_item,
                on_cookie_alert=on_alert,
                cookie_files={"acc1": "a1.txt", "acc2": "a2.txt", "acc3": "missing.txt"},
                cookies_dir=tmpdir,
                enabled=True,
                shadow_mode=False,
            )

            class _FakeSession:
                def __init__(self, **kw):
                    pass

                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

            with (
                mock.patch("streamrecorder_poller.aiohttp.ClientSession", _FakeSession),
                mock.patch.object(poller, "_fetch_targets", mock.AsyncMock(return_value=parse_targets_html(SAMPLE_HTML)[:1])),
                mock.patch.object(poller, "_fetch_recordings", mock.AsyncMock(return_value=SAMPLE_API)),
            ):
                summary = await poller.poll(trigger="manual")

            self.assertEqual(on_item.await_count, 1)
            self.assertEqual(summary["enqueued"], 1)
            self.assertEqual(summary["duplicates"], 1)
            self.assertEqual(summary["errors"], 1)
            on_alert.assert_awaited_once()
            self.assertEqual(on_alert.await_args.args[0], "streamrecorder_poller:acc3")


if __name__ == "__main__":
    unittest.main()
