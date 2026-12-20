import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from import_telegram_export import import_export, parse_export_video  # noqa: E402
from state_db import StateDB  # noqa: E402


def _load_topic_search(env_overrides: dict[str, str]):
    spec = importlib.util.spec_from_file_location(
        "topic_search_export_test",
        str(REPO_ROOT / "topic-search" / "app.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env_overrides, clear=False):
        spec.loader.exec_module(mod)
    return mod


class ImportTelegramExportTests(unittest.TestCase):
    def test_channel_export_import_dedup_and_search(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_export_test_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            export_path = base / "result.json"

            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10}})
            # Ein bereits nativ aus dem Forum indexierter Eintrag -> soll nicht ueberschrieben/gedoppelt werden
            db.append_vod_index({
                "key": "streamrecorder:already-in-forum",
                "job_id": "already-in-forum",
                "forum_chat_id": "-10099",
                "topic_id": 10,
                "message_id": 777,
                "streamer": "@Alice",
                "topic_name": "@Alice",
                "title": "Already Native",
                "platform": "tiktok",
                "recorded_at": "2026-12-10T10:00:00+00:00",
                "finished_at": "2026-12-10T11:00:00+00:00",
                "source": "streamrecorder",
            })
            db.close()

            export_payload = {
                "name": "Rippers Streamrecordings",
                "type": "public_channel",
                "id": 3708809644,
                "messages": [
                    {
                        "id": 100,
                        "type": "message",
                        "date": "2026-11-01T10:00:00",
                        "media_type": "video_file",
                        "file_size": 104857600,
                        "duration_seconds": 3600,
                        "text": (
                            "🎥 Neues Stream-Recording\n\n"
                            "👤 Streamer: @Alice\n"
                            "📌 Titel: Schon im Forum\n"
                            "📡 Plattform: 📱 TikTok\n"
                            "🆔 ID: already-in-forum"
                        ),
                    },
                    {
                        "id": 201,
                        "type": "message",
                        "date": "2026-10-15T20:00:00",
                        "media_type": "video_file",
                        "file_size": 524288000,
                        "duration_seconds": 1800,
                        "text": (
                            "🎥 Neues RSS-Video (Teil 1/2)\n\n"
                            "👤 Kanal: BobChannel\n"
                            "📌 Titel: Big Show Special\n"
                            "📡 Plattform: 🔴 YouTube\n"
                            "📅 Datum: 15.10.2026, 19:00 Uhr\n"
                            "⏱ Dauer: N/A\n"
                            "💾 Größe: 500 MB\n"
                            "🆔 ID: rss-big1"
                        ),
                    },
                    {
                        "id": 202,
                        "type": "message",
                        "date": "2026-10-15T20:01:00",
                        "media_type": "video_file",
                        "file_size": 314572800,
                        "duration_seconds": 1200,
                        "text": (
                            "🎥 Neues RSS-Video (Teil 2/2)\n\n"
                            "👤 Kanal: BobChannel\n"
                            "📌 Titel: Big Show Special\n"
                            "🆔 ID: rss-big1"
                        ),
                    },
                    {
                        "id": 301,
                        "type": "message",
                        "date": "2026-06-11T12:00:55",
                        "media_type": "video_file",
                        "file_name": "tiktok_@alice_2026-06-10 00-51-50_720p_OldStream.mp4",
                        "file_size": 31457280,
                        "duration_seconds": 409,
                        "text": "Alice Tiktok 10.06.26 Teil 1",
                    },
                    {
                        "id": 302,
                        "type": "message",
                        "date": "2026-06-11T12:01:05",
                        "media_type": "video_file",
                        "file_name": "tiktok_@alice_2026-06-10 01-51-50_720p_OldStream.mp4",
                        "file_size": 10485760,
                        "duration_seconds": 120,
                        "text": "Alice Tiktok 10.06.26 Teil 2",
                    },
                    {
                        "id": 400,
                        "type": "message",
                        "date": "2026-12-19T17:00:00",
                        "media_type": "video_file",
                        "text": "https://youtu.be/abc123",
                    },
                    {
                        "id": 500,
                        "type": "message",
                        "date": "2026-12-19T18:00:00",
                        "media_type": "sticker",
                        "text": "",
                    },
                ],
            }
            export_path.write_text(json.dumps(export_payload), encoding="utf-8")

            dry_stats = import_export(export_path, db_path, forum_chat_id="-10099", dry_run=True)
            self.assertEqual(dry_stats["video_messages"], 6)
            self.assertEqual(dry_stats["grouped_vods"], 4)
            self.assertEqual(dry_stats["skipped_existing_forum"], 1)
            self.assertEqual(dry_stats["written"], 3)

            stats = import_export(export_path, db_path, forum_chat_id="-10099", dry_run=False, rebuild_fts=True)
            self.assertEqual(stats["written"], 3)

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing.json"),
            })
            mod.INDEX.refresh_if_needed()

            # Unmapped Multi-Part RSS VOD ist ueber FTS5 auffindbar und hat direkten Channel-Link
            rss_res = mod.INDEX.search_vods("Big Show")
            self.assertEqual(rss_res["count"], 1)
            hit = rss_res["results"][0]
            self.assertEqual(hit["parts"], 2)
            self.assertEqual(hit["size_mb"], 800.0)
            self.assertEqual(hit["url"], "https://t.me/c/3708809644/201")
            self.assertEqual(hit["platform"], "youtube")

            # Legacy multi-part wurde auf @Alice (Topic 10) gemappt
            alice_topic = mod.INDEX.search("alice")
            self.assertEqual(alice_topic["count"], 1)
            titles = [v["title"] for v in alice_topic["results"][0]["vods"]]
            self.assertIn("Already Native", titles)

            # youtu.be wurde als youtube erkannt
            yt_res = mod.INDEX.search_vods("", platform="youtube")
            self.assertEqual(yt_res["count"], 2)

    def test_forum_export_keeps_native_topic_links(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_forum_export_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            export_path = base / "forum.json"
            export_payload = {
                "name": "RippersArchiv",
                "type": "public_supergroup",
                "id": 4489497092,
                "messages": [
                    {"id": 42, "type": "service", "action": "topic_created", "title": "@StreamerX"},
                    {
                        "id": 500,
                        "type": "message",
                        "date": "2026-10-01T12:00:00",
                        "reply_to_message_id": 42,
                        "media_type": "video_file",
                        "file_size": 1048576,
                        "text": "🎥 Neues Stream-Recording\n👤 Streamer: @StreamerX\n📌 Titel: Forum Test\n🆔 ID: f-1",
                    },
                ],
            }
            export_path.write_text(json.dumps(export_payload), encoding="utf-8")
            stats = import_export(export_path, db_path, forum_chat_id="-1004489497092", rebuild_fts=True)
            self.assertEqual(stats["is_forum"], 1)
            self.assertEqual(stats["mapped_topics"], 1)

            db = StateDB(str(db_path))
            rows, _ = db.query_recent_vods(42)
            db.close()
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]["direct_url"], "")
            self.assertEqual(rows[0]["topic_name"], "@StreamerX")


if __name__ == "__main__":
    unittest.main()
