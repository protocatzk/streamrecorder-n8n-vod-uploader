import unittest
from unittest import mock

from tests.test_helpers import FakeRequest, install_dependency_stubs, load_isolated_main

install_dependency_stubs()

from cross_source_dedup import (  # noqa: E402
    find_cross_source_duplicate,
    match_cross_source_candidate,
    parse_duration_seconds,
)


class CrossSourceDedupTests(unittest.IsolatedAsyncioTestCase):
    def test_duration_parser(self) -> None:
        self.assertEqual(parse_duration_seconds("02:15:30"), 8130.0)
        self.assertEqual(parse_duration_seconds("45:10"), 2710.0)
        self.assertEqual(parse_duration_seconds("1h 30m 5s"), 5405.0)
        self.assertEqual(parse_duration_seconds(1200), 1200.0)
        self.assertIsNone(parse_duration_seconds("N/A"))
        self.assertIsNone(parse_duration_seconds(""))

    def test_heuristic_matching(self) -> None:
        sr_job = {
            "key": "streamrecorder:123",
            "source": "streamrecorder",
            "streamer": "@Alice_Live",
            "title": "Abendstream Just Chatting",
            "duration": "2:00:00",
            "recorded_at": "2026-12-20T18:00:00+00:00",
        }
        rss_match = {
            "key": "rss:yt-abc",
            "source": "rss",
            "streamer": "AliceLive",
            "title": "Just Chatting Abendstream VOD",
            "duration": "2:02:00",
            "recorded_at": "2026-12-20T21:00:00+00:00",
        }
        hit = match_cross_source_candidate(sr_job, rss_match, window_hours=24, duration_tolerance_sec=180)
        self.assertIsNotNone(hit)
        self.assertEqual(hit["existing_source"], "rss")

        # Gleiche Quelle -> kein Cross-Source-Duplikat
        same_source = dict(rss_match, source="streamrecorder", key="streamrecorder:999")
        self.assertIsNone(match_cross_source_candidate(sr_job, same_source))

        # Dauer zu unterschiedlich -> kein Treffer
        diff_duration = dict(rss_match, duration="0:30:00")
        self.assertIsNone(match_cross_source_candidate(sr_job, diff_duration))

        # Zeitfenster ueberschritten -> kein Treffer
        old_vod = dict(rss_match, recorded_at="2026-12-10T18:00:00+00:00")
        self.assertIsNone(match_cross_source_candidate(sr_job, old_vod, window_hours=24))

        # Ohne Dauer aber mit hoher Titel-Aehnlichkeit -> Treffer
        no_dur_match = dict(rss_match, duration=None)
        self.assertIsNotNone(match_cross_source_candidate(sr_job, no_dur_match))

        # Ohne Dauer, niedriger Titel-Overlap und > 2h entfernt -> kein Fehlalarm
        no_dur_diff_title = dict(rss_match, duration=None, title="Komplett anderes Spiel", recorded_at="2026-12-21T02:00:00+00:00")
        self.assertIsNone(match_cross_source_candidate(sr_job, no_dur_diff_title))

        # Beste Auswahl ueber find_cross_source_duplicate
        closer = dict(rss_match, key="rss:closer", recorded_at="2026-12-20T18:30:00+00:00")
        best = find_cross_source_duplicate(sr_job, candidates=[rss_match, closer])
        self.assertEqual(best["existing_key"], "rss:closer")

    async def test_process_job_warn_vs_skip_modes(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            main_mod.DISK_MIN_FREE_GB = 0
            existing_payload = {
                "source": "rss",
                "recording_id": "rss-dup-1",
                "streamer": "Alice",
                "title": "Friday Night Stream",
                "duration": "1:30:00",
                "recorded_at": "2026-12-20T20:00:00+00:00",
            }
            existing_key = main_mod.JOB_STORE.key_for(existing_payload)
            await main_mod.JOB_STORE.acreate(existing_key, existing_payload, "rss-dup-1")

            incoming = {
                "source": "streamrecorder",
                "recording_id": "sr-dup-1",
                "streamer": "@alice",
                "title": "Friday Night Stream",
                "duration": "1:31:00",
                "recorded_at": "2026-12-20T21:00:00+00:00",
                "download_url": "https://example.invalid/sr.mp4",
            }

            # skip-Modus: bricht vor Download ab und sendet deduplizierten Alert
            main_mod.CROSS_SOURCE_DEDUP_MODE = "skip"
            with (
                mock.patch.object(main_mod, "send_cookie_alert", new=mock.AsyncMock(return_value=True)) as mock_alert,
                mock.patch.object(main_mod, "download_file", new=mock.AsyncMock()) as mock_dl,
            ):
                res, status = await main_mod.process_job(incoming)

            self.assertEqual(status, 200)
            self.assertEqual(res["status"], "skipped")
            self.assertEqual(res["reason"], "cross_source_duplicate")
            mock_dl.assert_not_called()
            mock_alert.assert_awaited_once()

            # warn-Modus: warnt, laedt aber trotzdem herunter
            main_mod.CROSS_SOURCE_DEDUP_MODE = "warn"
            incoming2 = dict(incoming, recording_id="sr-dup-2")

            async def _fake_dl(url, path, **kw):
                with open(path, "wb") as fh:
                    fh.write(b"fake")

            with (
                mock.patch.object(main_mod, "send_cookie_alert", new=mock.AsyncMock(return_value=True)) as mock_alert2,
                mock.patch.object(main_mod, "download_file", new=mock.AsyncMock(side_effect=_fake_dl)) as mock_dl2,
            ):
                # Kein Telegram-Client -> schlaegt spaeter beim Upload fehl, wichtig ist dass Download lief
                await main_mod.process_job(incoming2)

            mock_alert2.assert_awaited_once()
            mock_dl2.assert_awaited_once()
        finally:
            tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
