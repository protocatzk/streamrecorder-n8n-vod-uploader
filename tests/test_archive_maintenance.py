import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

import archive_maintenance as am  # noqa: E402
from state_db import StateDB  # noqa: E402


class _FakeTopicManager:
    def __init__(self, db: StateDB) -> None:
        self.db = db
        self.added: list[tuple[str, str, int]] = []

    def add_alias(self, chat_id: str, alias: str, topic_id: int) -> None:
        self.added.append((chat_id, alias, topic_id))
        with self.db._lock:
            self.db._conn.execute(
                "INSERT OR REPLACE INTO topics (chat_id, alias, topic_id) VALUES (?, ?, ?)",
                (chat_id, alias, topic_id),
            )
            self.db._conn.commit()


class ArchiveMaintenanceTests(unittest.TestCase):
    def test_generic_title_detection(self) -> None:
        for generic in ("", "VOD", "vod", "Stream", "Live", "2026-10-09", "2026-10-09 21-12-08", "abc"):
            self.assertTrue(am.is_generic_title(generic), f"expected generic: {generic!r}")
        for real in ("Late Night GTA RP", "Cooking Special Pasta", "Just Chatting Chill"):
            self.assertFalse(am.is_generic_title(real), f"expected non-generic: {real!r}")

    def test_scan_cross_source_ignore_preserve_and_remove(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_arc_maint_") as tmpdir:
            db = StateDB(str(Path(tmpdir) / "state.db"))
            try:
                # 1. Echtes Cross-Source-Paar (SR vs Legacy)
                db.append_vod_index({
                    "topic_id": 10, "message_id": 101, "streamer": "Alice", "topic_name": "@Alice",
                    "title": "Friday Night RP", "platform": "twitch", "duration": "2:00:00",
                    "size_mb": 2000, "recorded_at": "2026-10-01T20:00:00+00:00", "source": "streamrecorder",
                })
                db.append_vod_index({
                    "topic_id": 0, "message_id": 201, "streamer": "Alice", "topic_name": "Alice",
                    "title": "Friday Night RP", "platform": "twitch", "duration": "2:01:00",
                    "size_mb": 1950, "recorded_at": "2026-10-01T20:30:00+00:00", "source": "legacy",
                    "direct_url": "https://t.me/c/3708809644/201",
                })
                # 2. Same-Source generischer Titel ohne Dauer -> darf nicht matchen
                db.append_vod_index({
                    "topic_id": 20, "message_id": 301, "streamer": "Bob", "topic_name": "@Bob",
                    "title": "VOD", "platform": "tiktok", "duration": "",
                    "size_mb": 500, "recorded_at": "2026-10-02T10:00:00+00:00", "source": "legacy",
                })
                db.append_vod_index({
                    "topic_id": 20, "message_id": 302, "streamer": "Bob", "topic_name": "@Bob",
                    "title": "VOD", "platform": "tiktok", "duration": "",
                    "size_mb": 500, "recorded_at": "2026-10-02T10:20:00+00:00", "source": "legacy",
                })
                # 3. Same-Source echtes Duplikat (nur wenn cross_source_only=False)
                db.append_vod_index({
                    "topic_id": 30, "message_id": 401, "streamer": "Cara", "topic_name": "@Cara",
                    "title": "Unique Talk Show", "platform": "youtube", "duration": "45:00",
                    "size_mb": 700, "recorded_at": "2026-10-03T18:00:00+00:00", "source": "rss",
                })
                db.append_vod_index({
                    "topic_id": 30, "message_id": 402, "streamer": "Cara", "topic_name": "@Cara",
                    "title": "Unique Talk Show", "platform": "youtube", "duration": "45:10",
                    "size_mb": 705, "recorded_at": "2026-10-03T18:10:00+00:00", "source": "rss",
                })

                # Cross-Source-Only findet genau 1 Paar (Alice)
                s1 = am.scan_duplicates(db, cross_source_only=True, channel_username="RippersArchiv")
                self.assertEqual(s1["total_pairs"], 1)
                self.assertEqual(s1["cross_source_pairs"], 1)
                listed = am.list_duplicates(db, scope="cross", status="open")
                self.assertEqual(listed["total"], 1)
                pair_id = listed["results"][0]["id"]

                # Ignorieren bleibt bei Rescan erhalten
                self.assertTrue(am.set_duplicate_status(db, pair_id, "ignored"))
                s2 = am.scan_duplicates(db, cross_source_only=True)
                self.assertEqual(s2["preserved_non_open"], 1)
                self.assertEqual(am.list_duplicates(db, scope="cross", status="open")["total"], 0)
                self.assertEqual(am.list_duplicates(db, scope="cross", status="ignored")["total"], 1)

                # All-Scope findet auch Cara, aber nicht Bob ("VOD" generisch!)
                s3 = am.scan_duplicates(db, cross_source_only=False)
                self.assertEqual(s3["total_pairs"], 2)
                open_all = am.list_duplicates(db, scope="all", status="open")
                self.assertEqual(open_all["total"], 1)
                self.assertEqual(open_all["results"][0]["streamer"], "Cara")

                # Entfernen aus vod_index loest offenes Paar als resolved auf
                rm = am.remove_vod_from_index(db, 30, 402)
                self.assertEqual(rm["deleted_vods"], 1)
                self.assertEqual(rm["resolved_pairs"], 1)
                self.assertEqual(am.list_duplicates(db, scope="all", status="open")["total"], 0)
                self.assertEqual(am.list_duplicates(db, scope="all", status="resolved")["total"], 1)
            finally:
                db.close()

    def test_unmapped_list_and_map_alias_updates_topics_vods_and_manager(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_arc_unmap_") as tmpdir:
            db = StateDB(str(Path(tmpdir) / "state.db"))
            try:
                db.save_topics({"-10099": {"@alice_old": 10}})
                db.set_topic_title("-10099", 10, "Alice Archiv")
                db.append_vod_index({
                    "topic_id": 0, "message_id": 501, "streamer": "Alice", "topic_name": "Alice",
                    "title": "Legacy Stream 1", "platform": "twitch", "size_mb": 1000,
                    "recorded_at": "2026-10-01T12:00:00+00:00", "source": "legacy",
                })
                db.append_vod_index({
                    "topic_id": 0, "message_id": 502, "streamer": "Alice", "topic_name": "Alice",
                    "title": "Legacy Stream 2", "platform": "twitch", "size_mb": 800,
                    "recorded_at": "2026-10-02T12:00:00+00:00", "source": "legacy",
                })
                un = am.list_unmapped_streamers(db, "-10099")
                self.assertEqual(un["total_unmapped_vods"], 2)
                self.assertEqual(un["results"][0]["suggested_topic"]["topic_id"], 10)
                self.assertEqual(un["results"][0]["suggested_topic"]["display_name"], "Alice Archiv")

                tm = _FakeTopicManager(db)
                res = am.map_unmapped_alias(db, "-10099", "Alice", 10, topic_manager=tm)
                self.assertEqual(res["updated_vods"], 2)
                self.assertEqual(res["topic_label"], "Alice Archiv")
                self.assertEqual(tm.added, [("-10099", "Alice", 10)])
                self.assertEqual(am.list_unmapped_streamers(db, "-10099")["total_unmapped_vods"], 0)
            finally:
                db.close()

    def test_manual_upload_entry_builder_and_skip_markers(self) -> None:
        self.assertTrue(am.should_skip_manual_message("Neues Stream-Recording\nStreamer: @foo"))
        self.assertTrue(am.should_skip_manual_message("Neues RSS-Video\nKanal: Bar"))
        self.assertTrue(am.should_skip_manual_message("VOD-Übersicht"))
        self.assertFalse(am.should_skip_manual_message("Twitch Just Chatting Highlight"))

        with tempfile.TemporaryDirectory(prefix="vod_arc_manual_") as tmpdir:
            db = StateDB(str(Path(tmpdir) / "state.db"))
            try:
                db.save_topics({"-10099": {"@Alice": 10}})
                db.set_topic_title("-10099", 10, "Alice Live")
                entry = am.build_manual_vod_entry(
                    db,
                    forum_chat_id="-10099",
                    topic_id=10,
                    message_id=999,
                    caption="Mein manueller Twitch Upload\nNoch ne Zeile",
                    file_name="clip.mp4",
                    duration_sec=3665,
                    size_bytes=524288000,
                    msg_date_iso="2026-12-20T19:00:00+00:00",
                )
                self.assertEqual(entry["source"], "manual")
                self.assertEqual(entry["topic_id"], 10)
                self.assertEqual(entry["topic_name"], "Alice Live")
                self.assertEqual(entry["streamer"], "Alice Live")
                self.assertEqual(entry["platform"], "twitch")
                self.assertEqual(entry["title"], "Mein manueller Twitch Upload")
                self.assertEqual(entry["duration"], "1:01:05")
                self.assertEqual(entry["size_mb"], 500.0)
                self.assertFalse(am.has_vod_index_entry(db, 10, 999))
                db.append_vod_index(entry)
                self.assertTrue(am.has_vod_index_entry(db, 10, 999))
            finally:
                db.close()


if __name__ == "__main__":
    unittest.main()
