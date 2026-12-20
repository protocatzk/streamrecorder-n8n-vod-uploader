import json
import os
import tempfile
import types
import unittest
from datetime import datetime, timezone
from unittest import mock

from tests.test_helpers import FakeRequest, install_dependency_stubs, load_isolated_main

install_dependency_stubs()

from state_db import StateDB  # noqa: E402
from telegram_reports import (  # noqa: E402
    TELEGRAM_MAX_MESSAGE_LEN,
    DigestScheduler,
    TopicIndexManager,
    build_digest_html,
    next_digest_run_after,
    render_topic_index_html,
)


class MessageNotModifiedError(Exception):
    pass


class MessageIdInvalidError(Exception):
    pass


class ChatAdminRequiredError(Exception):
    pass


class TelegramReportsTests(unittest.IsolatedAsyncioTestCase):
    def test_render_topic_index_html_and_4096_limit(self) -> None:
        now = datetime(2026, 12, 20, 16, 0, tzinfo=timezone.utc)
        entries = [
            {
                "message_id": 500 + i,
                "message_ids": [500 + i, 501 + i] if i == 0 else [500 + i],
                "title": f"Stream <#{i}> & " + ("X" * 120),
                "duration": "01:23:45",
                "size_mb": 1536 if i == 0 else 450,
                "recorded_at": "2026-12-20T10:00:00Z",
                "finished_at": "2026-12-20T12:00:00+00:00",
            }
            for i in range(60)
        ]
        html = render_topic_index_html(
            topic_name="Alice <Live>",
            entries=entries,
            total_count=75,
            channel_username="RippersArchiv",
            forum_chat_id="-1002222222222",
            topic_id=42,
            updated_at=now,
        )
        self.assertLessEqual(len(html), TELEGRAM_MAX_MESSAGE_LEN)
        self.assertIn("Alice &lt;Live&gt;", html)
        self.assertIn("https://t.me/RippersArchiv/42/500", html)
        self.assertIn("1.50 GB", html)
        self.assertIn("2 Teile", html)
        self.assertIn("von 75 archivierten VODs", html)
        self.assertIn("20.12.2026 16:00 UTC", html)

    async def test_topic_index_manager_sqlite_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_topic_idx_sql_") as tmpdir:
            db = StateDB(os.path.join(tmpdir, "state.db"))
            try:
                db.append_vod_index({
                    "forum_chat_id": "-1002222222222",
                    "topic_id": 77,
                    "message_id": 1001,
                    "message_ids": [1001],
                    "streamer": "Alice",
                    "topic_name": "Alice",
                    "title": "First VOD",
                    "duration": "10:00",
                    "size_mb": 200,
                    "finished_at": "2026-12-20T10:00:00+00:00",
                })
                mgr = TopicIndexManager(
                    state_dir=tmpdir,
                    channel_username="RippersArchiv",
                    db=db,
                    enabled=True,
                    limit=2,
                )

                next_id = 900
                client = mock.AsyncMock()

                async def fake_send(*args, **kwargs):
                    nonlocal next_id
                    next_id += 1
                    return types.SimpleNamespace(id=next_id)

                client.send_message.side_effect = fake_send

                # 1. Erster Lauf erstellt & pinnt
                res1 = await mgr.refresh_topic(client, "-1002222222222", 77, "Alice")
                self.assertEqual(res1["status"], "created")
                self.assertTrue(res1["pinned"])
                self.assertEqual(res1["message_id"], 901)
                client.pin_message.assert_awaited_once_with(-1002222222222, 901, notify=False)
                self.assertEqual(client.send_message.await_args.kwargs["reply_to"], 77)
                self.assertEqual(db.get_topic_index_message_id("-1002222222222", 77), 901)

                # 2. Zweiter Lauf editiert bestehende Nachricht
                db.append_vod_index({
                    "forum_chat_id": "-1002222222222",
                    "topic_id": 77,
                    "message_id": 1002,
                    "message_ids": [1002],
                    "streamer": "Alice",
                    "topic_name": "Alice",
                    "title": "Second VOD",
                    "size_mb": 300,
                    "finished_at": "2026-12-20T11:00:00+00:00",
                })
                res2 = await mgr.refresh_topic(client, "-1002222222222", 77, "Alice")
                self.assertEqual(res2["status"], "updated")
                self.assertEqual(res2["message_id"], 901)
                self.assertIn("Second VOD", client.edit_message.await_args.args[2])

                # 3. MessageNotModifiedError wird ruhig ignoriert
                client.edit_message.side_effect = MessageNotModifiedError()
                res3 = await mgr.refresh_topic(client, "-1002222222222", 77, "Alice")
                self.assertEqual(res3["status"], "unchanged")

                # 4. Geloeschte Index-Nachricht wird neu erstellt (und ohne Pin-Recht trotzdem gespeichert)
                client.edit_message.side_effect = MessageIdInvalidError()
                client.pin_message.side_effect = ChatAdminRequiredError()
                res4 = await mgr.refresh_topic(client, "-1002222222222", 77, "Alice")
                self.assertEqual(res4["status"], "created")
                self.assertFalse(res4["pinned"])
                self.assertEqual(res4["message_id"], 902)
                self.assertEqual(db.get_topic_index_message_id("-1002222222222", 77), 902)

                # 5. refresh_all_topics
                client.edit_message.side_effect = None
                all_res = await mgr.refresh_all_topics(client, "-1002222222222", {77: "Alice", 99: "Empty"})
                self.assertEqual(all_res["updated"], 1)
                self.assertEqual(all_res["skipped"], 1)
                self.assertEqual(all_res["errors"], 0)
            finally:
                db.close()

    async def test_topic_index_manager_jsonl_fallback(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_topic_idx_json_") as tmpdir:
            idx_file = os.path.join(tmpdir, "vod_index.jsonl")
            rows = [
                {"topic_id": 5, "message_id": 10, "title": "Old", "finished_at": "2026-12-18T10:00:00+00:00"},
                {"topic_id": 5, "message_id": 11, "title": "Mid", "finished_at": "2026-12-19T10:00:00+00:00"},
                {"topic_id": 5, "message_id": 12, "title": "New", "finished_at": "2026-12-20T10:00:00+00:00"},
                {"topic_id": 5, "message_id": 12, "title": "New Updated", "finished_at": "2026-12-20T11:00:00+00:00"},
            ]
            with open(idx_file, "w", encoding="utf-8") as fh:
                for row in rows:
                    fh.write(json.dumps(row) + "\n")

            mgr = TopicIndexManager(
                state_dir=tmpdir,
                channel_username="",
                vod_index_file=idx_file,
                db=None,
                enabled=True,
                limit=2,
            )
            entries, total = mgr.get_recent_vods("-1002222222222", 5)
            self.assertEqual(total, 3)
            self.assertEqual([e["title"] for e in entries], ["New Updated", "Mid"])

            client = mock.AsyncMock()
            client.send_message.return_value = types.SimpleNamespace(id=321)
            res = await mgr.refresh_topic(client, "-1002222222222", 5, "Streamer5")
            self.assertEqual(res["status"], "created")
            self.assertEqual(mgr.get_pinned_message_id("-1002222222222", 5), 321)
            self.assertIn("https://t.me/c/2222222222/5/12", client.send_message.await_args.args[1])

    def test_next_digest_run_after(self) -> None:
        # Daily: vor Zielzeit -> heute; nach Zielzeit -> morgen
        self.assertEqual(
            next_digest_run_after(datetime(2026, 12, 20, 7, 30, tzinfo=timezone.utc), "daily", hour_utc=8),
            datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
        )
        self.assertEqual(
            next_digest_run_after(datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc), "daily", hour_utc=8),
            datetime(2026, 12, 21, 8, 0, tzinfo=timezone.utc),
        )
        # Weekly: 2026-12-20 ist Sonntag (weekday=6); Montag (0) ist 2026-12-21
        self.assertEqual(
            next_digest_run_after(
                datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc),
                "weekly",
                hour_utc=9,
                weekday=0,
            ),
            datetime(2026, 12, 21, 9, 0, tzinfo=timezone.utc),
        )
        # Am Zieltag nach Zielzeit -> naechste Woche
        self.assertEqual(
            next_digest_run_after(
                datetime(2026, 12, 21, 9, 5, tzinfo=timezone.utc),
                "weekly",
                hour_utc=9,
                weekday=0,
            ),
            datetime(2026, 12, 28, 9, 0, tzinfo=timezone.utc),
        )

    def test_build_digest_html_contents(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_digest_cookie_") as tmpdir:
            with open(os.path.join(tmpdir, "acc1.txt"), "w", encoding="utf-8") as fh:
                fh.write("cookie")
            text = build_digest_html(
                interval="weekly",
                vod_stats={
                    "count": 4,
                    "total_size_mb": 2048.0,
                    "total_all": 42,
                    "top_topics": [{"label": "Alice", "count": 3, "size_mb": 1500.0}],
                },
                job_stats={"queued": 1, "failed": 2, "retried": 1},
                rss_status={
                    "enabled": True,
                    "counts": {"retry": 3, "failed": 1, "live": 2, "challenge": 0},
                    "notube": {"authenticated": True, "plus": True},
                },
                sr_status={
                    "enabled": False,
                    "totals": {"errors": 0},
                },
                disk_info={"free_gb": 3.5, "total_gb": 100.0, "free_pct": 3.5, "used_pct": 96.5, "low": True},
                sr_cookie_files={"acc1": "acc1.txt", "acc2": "missing.txt"},
                cookies_dir=tmpdir,
                now_dt=datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc),
            )
            self.assertIn("Wochen-Digest (letzte 7 Tage)", text)
            self.assertIn("4 VOD(s) · 2.00 GB", text)
            self.assertIn("Gesamt im Index: 42", text)
            self.assertIn("Alice (3)", text)
            self.assertIn("Queue: 1 offen · 2 Fehler · 1 Retries", text)
            self.assertIn("RSS: 3 Retry · 1 Fehler · 2 Live · 0 Captcha", text)
            self.assertIn("🔴", text)
            self.assertIn("3.5 GB frei", text)
            self.assertIn("SR <code>acc1</code>: 📄 vorhanden", text)
            self.assertIn("SR <code>acc2</code>: ❌ Datei fehlt", text)
            self.assertIn("notube: ✅ eingeloggt (Plus)", text)

    async def test_digest_scheduler_sqlite_preview_and_send(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_digest_sql_") as tmpdir:
            db = StateDB(os.path.join(tmpdir, "state.db"))
            try:
                db.append_vod_index({
                    "topic_id": 1,
                    "message_id": 10,
                    "streamer": "Alice",
                    "topic_name": "Alice",
                    "title": "Recent",
                    "size_mb": 512.0,
                    "finished_at": "2026-12-20T06:00:00+00:00",
                })
                db.append_vod_index({
                    "topic_id": 1,
                    "message_id": 9,
                    "streamer": "Alice",
                    "topic_name": "Alice",
                    "title": "Old",
                    "size_mb": 512.0,
                    "finished_at": "2026-12-10T06:00:00+00:00",
                })
                client = mock.AsyncMock()
                scheduler = DigestScheduler(
                    state_dir=tmpdir,
                    db=db,
                    enabled=True,
                    interval="daily",
                    hour_utc=8,
                    get_client=lambda: client,
                    get_targets=lambda: ["@Ripperchieff", "-100999"],
                    get_job_stats=lambda: {"queued": 0, "failed": 0, "retried": 0},
                    get_rss_status=lambda: {"enabled": False, "notube": {}},
                    get_sr_status=lambda: {"enabled": True, "shadow_mode": True, "accounts": [{"account": "a1", "ok": True}], "totals": {"errors": 0}},
                )
                now = datetime(2026, 12, 20, 8, 0, tzinfo=timezone.utc)
                preview = await scheduler.send_digest(dry_run=True, now_dt=now)
                self.assertEqual(preview["status"], "preview")
                self.assertIn("1 VOD(s) · 512 MB", preview["message"])
                self.assertIn("Gesamt im Index: 2", preview["message"])
                self.assertIn("SR <code>a1</code>: ✅ OK", preview["message"])
                client.send_message.assert_not_awaited()

                sent = await scheduler.send_digest(dry_run=False, now_dt=now)
                self.assertEqual(sent["status"], "sent")
                self.assertEqual(sent["sent"], 2)
                self.assertEqual(db.get_meta("digest_last_sent_at"), str(now.timestamp()))
            finally:
                db.close()

    async def test_main_endpoints_integration(self) -> None:
        main_mod, tmpdir = load_isolated_main()
        try:
            health = await main_mod.handle_health(FakeRequest(path="/health"))
            self.assertIn("topic_index", health.body)
            self.assertIn("digest", health.body)

            d_status = await main_mod.handle_digest_status(FakeRequest(path="/digest/status"))
            self.assertEqual(d_status.status, 200)
            self.assertFalse(d_status.body["enabled"])

            d_preview = await main_mod.handle_digest_send(
                FakeRequest(path="/digest/send", query={"dry_run": "1"})
            )
            self.assertEqual(d_preview.status, 200)
            self.assertEqual(d_preview.body["status"], "preview")
            self.assertIn("Tages-Digest", d_preview.body["message"])

            main_mod.state.telegram_client = mock.AsyncMock()
            main_mod.state.telegram_client.send_message.return_value = types.SimpleNamespace(id=777)
            await main_mod.JOB_STORE.aappend_vod_index({
                "forum_chat_id": "-1002222222222",
                "topic_id": 55,
                "message_id": 123,
                "streamer": "Test",
                "topic_name": "Test",
                "title": "Smoke VOD",
                "size_mb": 100,
                "finished_at": "2026-12-20T12:00:00+00:00",
            })
            refresh_resp = await main_mod.handle_topic_index_refresh(
                FakeRequest(path="/topics/index/refresh", payload={"topic_id": 55})
            )
            self.assertEqual(refresh_resp.status, 200)
            self.assertEqual(refresh_resp.body["status"], "created")
            self.assertEqual(refresh_resp.body["message_id"], 777)
        finally:
            tmpdir.cleanup()
