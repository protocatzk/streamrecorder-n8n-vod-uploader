import json
import os
import tempfile
import unittest

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

from rss_archiver import RssArchiver  # noqa: E402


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


if __name__ == "__main__":
    unittest.main()
