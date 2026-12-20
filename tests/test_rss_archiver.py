import asyncio
import json
import os
import tempfile
import unittest
from unittest import mock

from tests.test_helpers import FakeRequest, install_dependency_stubs, load_isolated_main

install_dependency_stubs()

from rss_archiver import RssArchiver, RssItem  # noqa: E402
from state_db import StateDB  # noqa: E402


class RssArchiverStateTests(unittest.IsolatedAsyncioTestCase):
    async def test_save_state_async_persists_clean_json_without_tmp_leftover(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_test_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")

            async def _noop_on_item(_item):
                return {"status": "success"}

            archiver = RssArchiver(
                on_item=_noop_on_item,
                state_file=state_file,
                enabled=False,
            )
            archiver._state["items"]["item-1"] = {"s": "archived", "t": 123, "ti": "Video 1"}
            await archiver._save_state_async()

            self.assertTrue(os.path.exists(state_file))
            self.assertFalse(os.path.exists(f"{state_file}.tmp"))
            with open(state_file, "r", encoding="utf-8") as fh:
                loaded = json.load(fh)
            self.assertEqual(loaded["items"]["item-1"]["s"], "archived")

    async def test_save_state_async_prunes_above_20000_items_keeping_newest(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_prune_test_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")

            async def _noop_on_item(_item):
                return {"status": "success"}

            archiver = RssArchiver(
                on_item=_noop_on_item,
                state_file=state_file,
                enabled=False,
            )
            archiver._state["items"] = {
                f"k{i}": {"s": "archived", "t": i}
                for i in range(20005)
            }
            await archiver._save_state_async()

            self.assertEqual(len(archiver._state["items"]), 20000)
            self.assertNotIn("k0", archiver._state["items"])
            self.assertIn("k20004", archiver._state["items"])

    async def test_toggle_persists_in_sqlite_and_json(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_toggle_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")
            db = StateDB(os.path.join(tmpdir, "state.db"))
            try:
                async def _noop(_item):
                    return {"status": "success"}

                a1 = RssArchiver(on_item=_noop, state_file=state_file, enabled=True, db=db)
                self.assertTrue(a1.enabled)
                res_off = a1.set_enabled(False, abort_active=True)
                self.assertFalse(res_off["enabled"])
                a1.stop()

                # Neustart mit env enabled=True -> DB-Override "aus" gewinnt!
                a2 = RssArchiver(on_item=_noop, state_file=state_file, enabled=True, db=db)
                self.assertFalse(a2.enabled)
                self.assertFalse(a2.trigger())
                poll_res = await a2.poll(trigger="manual")
                self.assertEqual(poll_res["status"], "disabled")

                res_on = a2.set_enabled(True)
                self.assertTrue(res_on["enabled"])
                a2.stop()
                a3 = RssArchiver(on_item=_noop, state_file=state_file, enabled=False, db=db)
                self.assertTrue(a3.enabled)
            finally:
                db.close()

    async def test_abort_current_cancels_stuck_item_and_keeps_worker_alive(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_abort_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")
            started_first = asyncio.Event()
            finished_second = asyncio.Event()

            async def _on_item(item):
                if item.key == "stuck":
                    started_first.set()
                    await asyncio.sleep(60)
                finished_second.set()
                return {"status": "success"}

            archiver = RssArchiver(on_item=_on_item, state_file=state_file, enabled=True)
            item1 = RssItem(
                key="stuck",
                url="https://youtube.com/watch?v=stuck",
                title="Stuck Video",
                channel="Ch",
                feed="F",
                published=1,
                media_url="https://example.invalid/v.mp4",
                thumbnail=None,
                platform="youtube",
                duration=10,
            )
            item2 = RssItem(
                key="next",
                url="https://youtube.com/watch?v=next",
                title="Next Video",
                channel="Ch",
                feed="F",
                published=2,
                media_url="https://example.invalid/v2.mp4",
                thumbnail=None,
                platform="youtube",
                duration=10,
            )
            worker = asyncio.create_task(archiver._worker_loop())
            archiver._worker_task = worker
            try:
                archiver._enqueue(item1, 0)
                await asyncio.wait_for(started_first.wait(), timeout=2.0)
                self.assertIsNotNone(archiver.status()["current_item"])

                aborted = archiver.abort_current()
                self.assertEqual(aborted["aborted_item"]["key"], "stuck")
                await asyncio.sleep(0.05)

                # Worker laeuft weiter und verarbeitet das naechste Item!
                archiver._enqueue(item2, 0)
                await asyncio.wait_for(finished_second.wait(), timeout=2.0)
                self.assertEqual(archiver._state["items"]["stuck"]["s"], "skipped")
                self.assertEqual(archiver._state["items"]["next"]["s"], "archived")
            finally:
                archiver.stop()
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass

    async def test_item_timeout_releases_stuck_worker(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_timeout_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")
            started = asyncio.Event()

            async def _hang(_item):
                started.set()
                await asyncio.sleep(60)
                return {"status": "success"}

            archiver = RssArchiver(on_item=_hang, state_file=state_file, enabled=True)
            # Im Test direkt kurzes Timeout setzen (min-clamp im __init__ ist 60s)
            archiver.item_timeout = 0.05
            item = RssItem(
                key="slow",
                url="https://youtube.com/watch?v=slow",
                title="Slow Video",
                channel="Ch",
                feed="F",
                published=1,
                media_url="https://example.invalid/v.mp4",
                thumbnail=None,
                platform="youtube",
                duration=10,
            )
            worker = asyncio.create_task(archiver._worker_loop())
            archiver._worker_task = worker
            try:
                archiver._enqueue(item, 0)
                await asyncio.wait_for(started.wait(), timeout=2.0)
                await asyncio.sleep(0.15)
                self.assertFalse(archiver._worker_busy)
                self.assertIsNone(archiver._current_item)
                self.assertEqual(archiver._state["items"]["slow"]["s"], "retry")
                self.assertIn("Timeout", archiver._state["items"]["slow"]["r"])
            finally:
                archiver.stop()
                worker.cancel()
                try:
                    await worker
                except asyncio.CancelledError:
                    pass

    async def test_download_video_forwards_cancel_check_to_resolve(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_rss_cc_") as tmpdir:
            state_file = os.path.join(tmpdir, "rss_state.json")

            async def _noop(_item):
                return {"status": "success"}

            archiver = RssArchiver(on_item=_noop, state_file=state_file, enabled=False)
            marker = lambda: None
            with (
                mock.patch.object(archiver.notube, "resolve", mock.AsyncMock(return_value="job")) as resolve_mock,
                mock.patch.object(archiver.notube, "download", mock.AsyncMock(return_value="/tmp/x.mp4")) as dl_mock,
            ):
                await archiver.download_video("https://youtube.com/watch?v=1", "/tmp/x", cancel_check=marker)
                resolve_mock.assert_awaited_once_with("https://youtube.com/watch?v=1", cancel_check=marker)
                dl_mock.assert_awaited_once()

    async def test_main_rss_toggle_abort_and_force_cancel(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            # Force-cancel eskaliert auch nach vorheriger Abbruchanforderung
            started = asyncio.Event()

            async def _stuck_job():
                started.set()
                await asyncio.sleep(60)

            task = asyncio.create_task(_stuck_job())
            key = "rss:stuck-1"
            main_mod.state.job_tasks[key] = task
            main_mod.state.job_active.add(key)
            main_mod.state.job_running.add(key)
            main_mod.state.active_job = {"key": key, "source": "rss", "stage": "downloading"}

            await started.wait()
            first = main_mod.request_job_cancel(key)
            self.assertEqual(first, "cancelling")
            second = main_mod.request_job_cancel(key)
            self.assertEqual(second, "already_requested")
            forced = main_mod.request_job_cancel(key, force=True)
            self.assertEqual(forced, "force_cancelling")
            await asyncio.sleep(0.05)
            self.assertTrue(task.cancelled())

            # Toggle off & abort endpoints
            main_mod.rss_archiver.enabled = True
            resp_off = await main_mod.handle_rss_toggle(
                FakeRequest(path="/rss/toggle", payload={"enabled": False, "abort_active": True})
            )
            self.assertEqual(resp_off.status, 200)
            self.assertFalse(resp_off.body["enabled"])
            self.assertFalse(main_mod.rss_archiver.enabled)

            resp_abort = await main_mod.handle_rss_abort(FakeRequest(path="/rss/abort"))
            self.assertEqual(resp_abort.status, 200)
            self.assertEqual(resp_abort.body["status"], "ok")
        finally:
            tmpdir.cleanup()


if __name__ == "__main__":
    unittest.main()
