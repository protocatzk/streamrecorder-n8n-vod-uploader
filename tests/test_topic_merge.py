import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.test_helpers import FakeRequest, install_dependency_stubs

install_dependency_stubs()

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

from state_db import StateDB  # noqa: E402
from topic_manager import TopicManager  # noqa: E402
import topic_merge  # noqa: E402
from topic_routes import make_topic_handlers  # noqa: E402


class _FakeTopicManager(TopicManager):
    def __init__(self, cache_file: str, db: StateDB) -> None:
        super().__init__(cache_file=cache_file, db=db)
        self.next_topic_id = 99
        self.next_msg_id = 5000
        self.forwarded_batches: list[tuple[int, list[int], bool]] = []
        self.closed_topics: list[int] = []
        self.deleted_topics: list[int] = []
        self.fail_on_call: int | None = None
        self.active_guard_observed: list[bool] = []
        self._coord = None

    async def _create_forum_topic(self, client, forum_chat_id, title, icon_color=None) -> int:
        tid = self.next_topic_id
        self.next_topic_id += 1
        self.set_topic_title(str(forum_chat_id), tid, title)
        return tid

    async def forward_messages_to_topic(
        self, client, from_chat, to_forum_chat, message_ids, topic_id, drop_author=True, max_flood_retries=3
    ) -> list[int]:
        call_num = len(self.forwarded_batches) + 1
        if self._coord is not None:
            self.active_guard_observed.append(
                self._coord.is_active_merge_target(self.db, str(to_forum_chat), int(topic_id))
            )
        if self.fail_on_call is not None and call_num == self.fail_on_call:
            raise RuntimeError("Simulated Telegram error")
        self.forwarded_batches.append((int(topic_id), list(message_ids), bool(drop_author)))
        out = []
        for _ in message_ids:
            out.append(self.next_msg_id)
            self.next_msg_id += 1
        return out

    async def close_forum_topic(self, client, forum_chat_id, topic_id) -> None:
        self.closed_topics.append(int(topic_id))

    async def delete_forum_topic(self, client, forum_chat_id, topic_id) -> int:
        self.deleted_topics.append(int(topic_id))
        return 1


class _FakeIndexManager:
    enabled = True

    def __init__(self) -> None:
        self.refreshed: list[tuple[str, int, str]] = []

    async def refresh_topic(self, client, forum_chat_id, topic_id, topic_name="") -> None:
        self.refreshed.append((str(forum_chat_id), int(topic_id), str(topic_name)))


class TopicMergeTests(unittest.TestCase):
    def _setup_env(self):
        tmp = tempfile.TemporaryDirectory(prefix="topic_merge_test_")
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        db = StateDB(str(base / "state.db"))
        self.addCleanup(db.close)
        chat_id = "-10099"
        tm = _FakeTopicManager(str(base / "topics_cache.json"), db=db)
        tm.add_alias(chat_id, "@AliceOld", 10)
        tm.add_alias(chat_id, "AliceTwitch", 10)
        tm.add_alias(chat_id, "@AliceYT", 20)
        tm.add_alias(chat_id, "@Unrelated", 30)
        db.set_topic_title(chat_id, 10, "Alice Main")
        db.set_topic_title(chat_id, 20, "Alice YouTube")
        db.set_topic_title(chat_id, 30, "Unrelated Streamer")

        # Chronological order: 201 (Jan) < 101 (Feb, 2 parts) < 103 (Mar)
        db.append_vod_index({
            "key": "vod-103",
            "forum_chat_id": chat_id,
            "topic_id": 10,
            "message_id": 103,
            "message_ids": [103],
            "streamer": "@AliceOld",
            "topic_name": "Alice Main",
            "title": "March Stream",
            "platform": "twitch",
            "recorded_at": "2026-03-01T10:00:00+00:00",
            "finished_at": "2026-03-01T12:00:00+00:00",
            "source": "streamrecorder",
        })
        db.append_vod_index({
            "key": "vod-201",
            "forum_chat_id": chat_id,
            "topic_id": 20,
            "message_id": 201,
            "message_ids": [201],
            "streamer": "@AliceYT",
            "topic_name": "Alice YouTube",
            "title": "January Cooking",
            "platform": "youtube",
            "recorded_at": "2026-01-15T10:00:00+00:00",
            "finished_at": "2026-01-15T11:00:00+00:00",
            "source": "rss",
        })
        db.append_vod_index({
            "key": "vod-101",
            "forum_chat_id": chat_id,
            "topic_id": 10,
            "message_id": 101,
            "message_ids": [101, 102],
            "streamer": "@AliceOld",
            "topic_name": "Alice Main",
            "title": "February Multi",
            "platform": "twitch",
            "recorded_at": "2026-02-10T10:00:00+00:00",
            "finished_at": "2026-02-10T14:00:00+00:00",
            "source": "streamrecorder",
        })
        db.set_topic_index_message_id(chat_id, 10, 9001)
        db.set_topic_index_message_id(chat_id, 20, 9002)
        return db, tm, chat_id

    def test_preview_validates_counts_aliases_collisions_and_active_jobs(self) -> None:
        db, tm, chat_id = self._setup_env()
        preview = topic_merge.preview_topic_merge(db, tm, chat_id, [10, 20], "Alice Unified")
        self.assertTrue(preview["can_merge"])
        self.assertEqual(preview["total_vods"], 3)
        self.assertEqual(preview["total_messages"], 4)
        self.assertIn("Alice Unified", preview["merged_aliases"])
        self.assertIn("@AliceOld", preview["merged_aliases"])
        self.assertIn("@AliceYT", preview["merged_aliases"])
        self.assertIn("Alice Main", preview["merged_aliases"])

        # Name colliding with unrelated topic #30 blocks merge
        collision = topic_merge.preview_topic_merge(db, tm, chat_id, [10, 20], "@unrelated")
        self.assertFalse(collision["can_merge"])
        self.assertTrue(any("#30" in w for w in collision["warnings"]))

        # Active upload job on source topic blocks merge
        db.upsert_job({
            "key": "active-1",
            "job_id": "j1",
            "status": "uploading",
            "stage": "uploading",
            "topic_id": 10,
            "payload": {"title": "Live"},
            "created_at": "2026-03-02T00:00:00+00:00",
            "updated_at": "2026-03-02T00:00:00+00:00",
        })
        blocked = topic_merge.preview_topic_merge(db, tm, chat_id, [10, 20], "Alice Unified")
        self.assertFalse(blocked["can_merge"])
        self.assertEqual(len(blocked["active_jobs"]), 1)

    def test_full_merge_forwards_chronologically_switches_atomically_and_compresses_chains(self) -> None:
        db, tm, chat_id = self._setup_env()
        coord = topic_merge.TopicMergeCoordinator(throttle_seconds=0.0)
        tm._coord = coord
        idx_mgr = _FakeIndexManager()

        # Add a completed job and a duplicate pair referencing source topic #10
        db.upsert_job({
            "key": "done-1",
            "job_id": "jdone",
            "status": "done",
            "stage": "done",
            "topic_id": 10,
            "payload": {"title": "Old"},
            "created_at": "2026-01-01T00:00:00+00:00",
            "updated_at": "2026-01-01T00:00:00+00:00",
        })
        with db._lock:
            db._conn.execute(
                """
                INSERT INTO archive_duplicate_pairs
                (pair_key, status, streamer, cross_source, diff_hours, a_topic_id, a_message_id, b_topic_id, b_message_id, detected_at, updated_at)
                VALUES ('p1', 'open', 'alice', 1, 1.0, 10, 103, 20, 201, '2026-03-01', '2026-03-01')
                """
            )
            db._conn.commit()

        job = asyncio.run(
            coord.start_merge(
                db,
                tm,
                client=object(),
                chat_id=chat_id,
                source_topic_ids=[10, 20],
                target_title="Alice Unified",
                topic_index_manager=idx_mgr,
                wait=True,
            )
        )
        self.assertEqual(job["status"], "completed")
        self.assertEqual(job["target_topic_id"], 99)
        self.assertEqual(job["forwarded_vods"], 3)
        self.assertEqual(job["forwarded_messages"], 4)

        # Manual-upload guard was active during every single forward call and cleared after completion
        self.assertEqual(tm.active_guard_observed, [True, True, True])
        self.assertFalse(coord.is_active_merge_target(db, chat_id, 99))

        # Strictly chronological order: 201 (Jan) -> [101, 102] (Feb) -> 103 (Mar)
        self.assertEqual(
            tm.forwarded_batches,
            [(99, [201], True), (99, [101, 102], True), (99, [103], True)],
        )

        # All VODs now live in topic #99 with new message IDs
        vods, total = db.query_recent_vods(99, limit=10, forum_chat_id=chat_id)
        self.assertEqual(total, 3)
        by_title = {v["title"]: v for v in vods}
        self.assertEqual(by_title["January Cooking"]["message_ids"], [5000])
        self.assertEqual(by_title["February Multi"]["message_ids"], [5001, 5002])
        self.assertEqual(by_title["March Stream"]["message_ids"], [5003])
        self.assertEqual(db.query_recent_vods(10, limit=10, forum_chat_id=chat_id)[1], 0)
        self.assertEqual(db.query_recent_vods(20, limit=10, forum_chat_id=chat_id)[1], 0)

        # Aliases & topic_meta switched cleanly
        aliases = tm.list_topics(chat_id)
        self.assertEqual(aliases["Alice Unified"], 99)
        self.assertEqual(aliases["@AliceOld"], 99)
        self.assertEqual(aliases["@AliceYT"], 99)
        self.assertEqual(aliases["@Unrelated"], 30)
        titles = db.load_topic_titles(chat_id)[chat_id]
        self.assertEqual(titles[99], "Alice Unified")
        self.assertNotIn(10, titles)
        self.assertNotIn(20, titles)

        # Redirects & pinned index cleanup/refresh
        self.assertEqual(db.load_topic_redirects(chat_id)[chat_id], {10: 99, 20: 99})
        self.assertIsNone(db.get_topic_index_message_id(chat_id, 10))
        self.assertIsNone(db.get_topic_index_message_id(chat_id, 20))
        self.assertEqual(idx_mgr.refreshed, [(chat_id, 99, "Alice Unified")])

        # Duplicate pair remapped to new topic & message IDs
        with db._lock:
            dup = db._conn.execute("SELECT a_topic_id, a_message_id, b_topic_id, b_message_id FROM archive_duplicate_pairs WHERE pair_key = 'p1'").fetchone()
        self.assertEqual((dup["a_topic_id"], dup["a_message_id"], dup["b_topic_id"], dup["b_message_id"]), (99, 5003, 99, 5000))

        # Second merge (99 + 30 -> 100) compresses existing redirect chains 10 -> 100, 20 -> 100
        job2 = asyncio.run(
            coord.start_merge(
                db, tm, client=object(), chat_id=chat_id,
                source_topic_ids=[99, 30], target_title="Mega Unified", wait=True,
            )
        )
        self.assertEqual(job2["status"], "completed")
        self.assertEqual(job2["target_topic_id"], 100)
        self.assertEqual(db.load_topic_redirects(chat_id)[chat_id], {10: 100, 20: 100, 30: 100, 99: 100})
        self.assertEqual(db.resolve_topic_redirect(chat_id, 10), 100)

    def test_resume_after_failure_and_abort_preserves_sources(self) -> None:
        db, tm, chat_id = self._setup_env()
        coord = topic_merge.TopicMergeCoordinator(throttle_seconds=0.0)
        tm.fail_on_call = 2

        failed = asyncio.run(
            coord.start_merge(
                db, tm, client=object(), chat_id=chat_id,
                source_topic_ids=[10, 20], target_title="Alice Unified", wait=True,
            )
        )
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(failed["forwarded_vods"], 1)
        # Source topics must still be completely untouched before cutover
        self.assertEqual(db.query_recent_vods(10, limit=10, forum_chat_id=chat_id)[1], 2)
        self.assertEqual(db.query_recent_vods(20, limit=10, forum_chat_id=chat_id)[1], 1)

        # Resume continues from VOD #2 without duplicating VOD #1
        tm.fail_on_call = None
        resumed = asyncio.run(
            coord.resume_merge(db, tm, client=object(), merge_id=failed["id"], wait=True)
        )
        self.assertEqual(resumed["status"], "completed")
        self.assertEqual(resumed["forwarded_vods"], 3)
        self.assertEqual(len(tm.forwarded_batches), 3)

        # Test abort on a new failed merge deletes target topic and leaves sources untouched
        db2, tm2, chat_id2 = self._setup_env()
        tm2.fail_on_call = 1
        failed2 = asyncio.run(
            coord.start_merge(
                db2, tm2, client=object(), chat_id=chat_id2,
                source_topic_ids=[10, 20], target_title="Abort Me", wait=True,
            )
        )
        self.assertEqual(failed2["status"], "failed")
        aborted = asyncio.run(
            coord.abort_merge(db2, tm2, client=object(), merge_id=failed2["id"], delete_target_topic=True)
        )
        self.assertEqual(aborted["job"]["status"], "aborted")
        self.assertTrue(aborted["target_deleted"])
        self.assertEqual(tm2.deleted_topics, [99])
        self.assertEqual(db2.query_recent_vods(10, limit=10, forum_chat_id=chat_id2)[1], 2)

    def test_cleanup_close_delete_and_http_handlers(self) -> None:
        db, tm, chat_id = self._setup_env()
        coord = topic_merge.TopicMergeCoordinator(throttle_seconds=0.0)
        ctx = SimpleNamespace(
            STATE_DB=db,
            topic_manager=tm,
            topic_merge=SimpleNamespace(merge_coordinator=coord),
            state=SimpleNamespace(telegram_client=object()),
            logger=SimpleNamespace(info=lambda *a, **k: None, error=lambda *a, **k: None, warning=lambda *a, **k: None),
            get_authed_session=lambda req: {"user": "@admin"},
            resolve_topic_chat=lambda raw=None: chat_id,
            _json_error=lambda msg, status=400: SimpleNamespace(status=status, body={"error": msg}),
        )
        handlers = make_topic_handlers(ctx)

        def decode(resp):
            return json.loads(resp.body.decode("utf-8")) if isinstance(resp.body, (bytes, bytearray)) else resp.body

        prev_resp = asyncio.run(
            handlers["handle_topic_merge_preview"](
                FakeRequest(payload={"chat_id": chat_id, "source_topic_ids": [10, 20], "target_title": "Alice Unified"})
            )
        )
        self.assertEqual(prev_resp.status, 200)
        self.assertEqual(decode(prev_resp)["total_vods"], 3)

        job = asyncio.run(
            coord.start_merge(
                db, tm, client=object(), chat_id=chat_id,
                source_topic_ids=[10, 20], target_title="Alice Unified", wait=True,
            )
        )
        req_close = FakeRequest(payload={"action": "close"})
        req_close.can_read_body = True
        req_close.match_info = {"id": str(job["id"])}
        res_close = asyncio.run(handlers["handle_topic_merge_cleanup"](req_close))
        self.assertEqual(res_close.status, 200)
        self.assertEqual(decode(res_close)["job"]["cleanup_status"], "closed")
        self.assertEqual(tm.closed_topics, [10, 20])

        req_del = FakeRequest(payload={"action": "delete"})
        req_del.can_read_body = True
        req_del.match_info = {"id": str(job["id"])}
        res_del = asyncio.run(handlers["handle_topic_merge_cleanup"](req_del))
        self.assertEqual(res_del.status, 200)
        self.assertEqual(decode(res_del)["job"]["cleanup_status"], "deleted")
        self.assertEqual(tm.deleted_topics, [10, 20])

    def test_forward_messages_deduplicates_update_message_id_and_new_channel_message(self) -> None:
        from unittest import mock
        import topic_manager as tm_mod

        class _FakeClient:
            def __init__(self) -> None:
                self.next_id = 40937

            async def get_input_entity(self, ref):
                return ref

            async def __call__(self, req):
                # Simuliert echte Telethon-Antwort: pro weitergeleiteter Nachricht
                # sowohl UpdateMessageID(id, random_id) als auch UpdateNewChannelMessage(message=Message(id))
                updates = []
                assigned = []
                for rid in req.random_id:
                    mid = self.next_id
                    self.next_id += 1
                    assigned.append((rid, mid))
                    updates.append(SimpleNamespace(id=mid, random_id=rid))
                for _, mid in assigned:
                    updates.append(SimpleNamespace(message=SimpleNamespace(id=mid)))
                return SimpleNamespace(updates=updates)

        class _FakeForwardReq:
            def __init__(self, **kw):
                self.random_id = kw["random_id"]

        rng = iter([111111, 222222, 333333])
        with tempfile.TemporaryDirectory() as tmp:
            mgr = TopicManager(cache_file=str(Path(tmp) / "topics.json"))
            client = _FakeClient()
            with (
                mock.patch.object(tm_mod, "ForwardMessagesRequest", _FakeForwardReq),
                mock.patch.object(tm_mod.helpers, "generate_random_long", side_effect=lambda: next(rng)),
            ):
                one = asyncio.run(mgr.forward_messages_to_topic(client, "-10099", "-10099", [307], 40936))
                self.assertEqual(one, [40937])
                two = asyncio.run(mgr.forward_messages_to_topic(client, "-10099", "-10099", [308, 309], 40936))
                self.assertEqual(two, [40938, 40939])


if __name__ == "__main__":
    unittest.main()
