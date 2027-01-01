import asyncio
import importlib.util
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from tests.test_helpers import install_dependency_stubs

install_dependency_stubs()

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))
from state_db import StateDB  # noqa: E402


def _load_topic_search(env_overrides: dict[str, str]):
    spec = importlib.util.spec_from_file_location(
        "topic_search_app_isolated",
        str(REPO_ROOT / "topic-search" / "app.py"),
    )
    mod = importlib.util.module_from_spec(spec)
    with mock.patch.dict(os.environ, env_overrides, clear=False):
        spec.loader.exec_module(mod)
    return mod


class TopicSearchTests(unittest.TestCase):
    def test_share_preview_uses_public_url_and_serves_image(self) -> None:
        mod = _load_topic_search({"PUBLIC_SEARCH_URL": "https://example.test/search"})
        with mock.patch.object(mod.web, "Response", create=True, side_effect=lambda **kw: kw):
            response = asyncio.run(mod.handle_index(None))
        self.assertIn('content="https://example.test/search/share.png"', response["text"])
        self.assertIn('name="twitter:card" content="summary_large_image"', response["text"])
        self.assertNotIn('__PUBLIC_SEARCH_URL__', response["text"])
        with mock.patch.object(mod.web, "FileResponse", create=True, side_effect=lambda path: path):
            image = asyncio.run(mod.handle_share_image(None))
        self.assertTrue(image.is_file())
        self.assertEqual(image.read_bytes()[:8], b"\x89PNG\r\n\x1a\n")

    def test_reads_sqlite_readonly_and_falls_back_to_files(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_search_test_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            topics_json = base / "topics_cache.json"
            vod_jsonl = base / "vod_index.jsonl"
            jobs_json = base / "jobs.json"

            # 1. Legacy-Datei-Modus (noch keine state.db vorhanden)
            topics_json.write_text(json.dumps({"-10099": {"@LegacyStreamer": 12}}), encoding="utf-8")
            vod_jsonl.write_text(
                json.dumps({"topic_id": 12, "message_id": 200, "title": "Legacy VOD", "finished_at": "2026-01-01T00:00:00+00:00"}) + "\n",
                encoding="utf-8",
            )
            jobs_json.write_text("{}", encoding="utf-8")

            mod_files = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(topics_json),
                "VOD_INDEX_FILE": str(vod_jsonl),
                "JOBS_FILE": str(jobs_json),
            })
            mod_files.INDEX.refresh_if_needed()
            res_files = mod_files.INDEX.search("legacy")
            self.assertEqual(res_files["schema_version"], 1)
            self.assertEqual(res_files["source"], "files")
            self.assertEqual(res_files["count"], 1)
            self.assertEqual(res_files["results"][0]["vods"][0]["title"], "Legacy VOD")

            # A renamed topic changes filters and API responses even at the same VOD count.
            request = SimpleNamespace(path_qs="/api/vods?streamer=NewName")
            old_etag = mod_files._compute_api_etag(request)
            newer = topics_json.stat().st_mtime + 2
            topics_json.write_text(json.dumps({"-10099": {"@NewName": 12}}), encoding="utf-8")
            os.utime(topics_json, (newer, newer))
            mod_files.INDEX.refresh_if_needed()
            self.assertEqual(mod_files.INDEX.search_vods(streamer="NewName")["total"], 1)
            self.assertEqual(mod_files.INDEX.search_vods(streamer="LegacyStreamer")["total"], 0)
            self.assertNotEqual(mod_files._compute_api_etag(request), old_etag)

            # 2. SQLite Read-Only-Modus
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@SqliteStreamer": 55}})
            db.append_vod_index({
                "topic_id": 55,
                "message_id": 301,
                "title": "SQLite VOD",
                "finished_at": "2026-02-01T00:00:00+00:00",
            })
            db.close()

            mod_sql = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing_topics.json"),
                "VOD_INDEX_FILE": str(base / "missing_vod.jsonl"),
                "JOBS_FILE": str(base / "missing_jobs.json"),
            })
            mod_sql.INDEX.refresh_if_needed()
            res_sql = mod_sql.INDEX.search("sqlite")
            self.assertEqual(res_sql["schema_version"], 1)
            self.assertEqual(res_sql["source"], "sqlite")
            self.assertEqual(res_sql["count"], 1)
            self.assertEqual(res_sql["results"][0]["topic_id"], 55)
            self.assertEqual(res_sql["results"][0]["vods"][0]["title"], "SQLite VOD")

    def test_refresh_keeps_sqlite_when_unchanged_and_legacy_files_exist(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_search_sticky_sqlite_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            topics_json = base / "topics_cache.json"
            vod_jsonl = base / "vod_index.jsonl"
            jobs_json = base / "jobs.json"

            # Legacy-Dateien ohne source-Feld liegen gleichzeitig auf Disk
            topics_json.write_text(json.dumps({"-10099": {"@Old": 12}}), encoding="utf-8")
            vod_jsonl.write_text(
                json.dumps({"topic_id": 12, "message_id": 200, "title": "Old JSONL VOD", "finished_at": "2026-01-01T00:00:00+00:00"}) + "\n",
                encoding="utf-8",
            )
            jobs_json.write_text("{}", encoding="utf-8")

            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10}})
            for idx, (mid, src) in enumerate([(101, "streamrecorder"), (102, "rss"), (103, "legacy")]):
                db.append_vod_index({
                    "topic_id": 10,
                    "message_id": mid,
                    "streamer": "@Alice",
                    "topic_name": "@Alice",
                    "title": f"SQLite {src} {idx}",
                    "platform": "twitch",
                    "finished_at": f"2026-12-0{idx + 1}T00:00:00+00:00",
                    "source": src,
                })
            db.close()

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(topics_json),
                "VOD_INDEX_FILE": str(vod_jsonl),
                "JOBS_FILE": str(jobs_json),
            })

            # Erster Refresh laedt SQLite
            mod.INDEX.refresh_if_needed()
            self.assertEqual(mod.INDEX._source, "sqlite")
            # Zweiter Refresh (unveraenderte state.db) darf NICHT auf files zurueckfallen
            mod.INDEX.refresh_if_needed()
            self.assertEqual(mod.INDEX._source, "sqlite")
            self.assertEqual(mod.INDEX._total_indexed_vods, 3)
            self.assertEqual(mod.INDEX.search_vods("", source="streamrecorder")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", source="rss")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", source="legacy")["total"], 1)

    def test_fts5_vod_search_filters_recent_and_rss_feeds(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_search_fts_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10, "@Bob": 20}})
            db.append_vod_index({
                "topic_id": 10,
                "message_id": 101,
                "streamer": "Alice",
                "topic_name": "@Alice",
                "title": "Late Night GTA 5 RP Special",
                "platform": "twitch",
                "duration": "2:15:00",
                "size_mb": 2048,
                "recorded_at": "2026-11-10T22:00:00+00:00",
                "finished_at": "2026-11-11T00:15:00+00:00",
                "source": "streamrecorder",
            })
            db.append_vod_index({
                "topic_id": 20,
                "message_id": 202,
                "streamer": "Bob",
                "topic_name": "@Bob",
                "title": "Cooking Stream with Pasta & Sauce",
                "platform": "youtube",
                "duration": "45:10",
                "size_mb": 650,
                "recorded_at": "2026-12-01T18:00:00+00:00",
                "finished_at": "2026-12-01T19:00:00+00:00",
                "source": "rss",
            })
            db.close()

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing_jobs.json"),
            })
            mod.INDEX.refresh_if_needed()

            # FTS5-Volltextsuche nach VOD-Titel (auch mit Sonderzeichen)
            res = mod.INDEX.search_vods("gta-5")
            self.assertEqual(res["count"], 1)
            self.assertEqual(res["results"][0]["message_id"], 101)
            if res["fts_available"]:
                self.assertEqual(res["engine"], "fts5")

            # Plattform-Filter
            yt = mod.INDEX.search_vods("", platform="youtube")
            self.assertEqual(yt["count"], 1)
            self.assertEqual(yt["results"][0]["streamer"], "Bob")
            self.assertEqual(yt["platforms"], ["twitch", "youtube"])

            # Datumsbereich-Filter
            nov = mod.INDEX.search_vods("", date_from="2026-11-01", date_to="2026-11-30")
            self.assertEqual(nov["count"], 1)
            self.assertEqual(nov["results"][0]["topic_id"], 10)

            # Neueste Uploads zuerst
            recent = mod.INDEX.search_vods("")
            self.assertEqual([r["message_id"] for r in recent["results"]], [202, 101])

            # RSS 2.0 Feed pro Topic (inkl. XML-Escaping von "&")
            topic_xml = mod.INDEX.topic_feed(20)
            self.assertIsNotNone(topic_xml)
            self.assertIn("<rss version=\"2.0\">", topic_xml)
            self.assertIn("Pasta &amp; Sauce", topic_xml)
            self.assertIsNone(mod.INDEX.topic_feed(99999))

            global_xml = mod.INDEX.recent_feed()
            self.assertIn("Late Night GTA 5 RP Special", global_xml)
            self.assertIn("Pasta &amp; Sauce", global_xml)

    def test_full_text_includes_jobs_and_unicode_terms(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = str(Path(tmpdir) / "state.db")
            db = StateDB(path)
            db.save_topics({"-10099": {"@Alice": 10}})
            db.append_vod_index({
                "topic_id": 10, "message_id": 101, "title": "Tokyo 東京", "platform": "twitch",
            })
            for mid in (101, 102):
                db.upsert_job({
                    "key": str(mid), "topic_id": 10, "forum_message_ids": [mid],
                    "payload": {"title": "Evening Show", "platform": "youtube"},
                })
            db.close()
            mod = _load_topic_search({"FORUM_CHAT_ID": "-10099", "STATE_DB_FILE": path})
            mod.INDEX.refresh_if_needed()
            for fts in (mod.INDEX._fts_available, False):
                with mock.patch.object(mod.INDEX, "_fts_available", fts):
                    for query, ids in [
                        ("東京", [101]), ("大阪", []), ("Tokyo platform:twitch", [101]),
                        ('"Evening Show" platform:youtube', [102]), ("Alice Evening", [102]),
                    ]:
                        with self.subTest(fts=fts, query=query):
                            rows = mod.INDEX.search_vods(query)["results"]
                            self.assertEqual([v["message_id"] for v in rows], ids)

    def test_archive_explorer_facets_filters_sort_pagination_and_spotlight(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_archive_exp_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10, "@Bob": 20}})
            db.append_vod_index({
                "topic_id": 10,
                "message_id": 101,
                "message_ids": [101, 102],
                "streamer": "@Alice",
                "topic_name": "@Alice",
                "title": "Long Twitch Stream",
                "platform": "twitch",
                "duration": "3:00:00",
                "size_mb": 3072,
                "recorded_at": "2026-10-10T20:00:00+00:00",
                "finished_at": "2026-10-10T23:00:00+00:00",
                "source": "streamrecorder",
            })
            db.append_vod_index({
                "topic_id": 20,
                "message_id": 201,
                "message_ids": [201],
                "streamer": "@Bob",
                "topic_name": "@Bob",
                "title": "Short YT Clip",
                "platform": "youtube",
                "duration": "15:00",
                "size_mb": 200,
                "recorded_at": "2026-11-15T12:00:00+00:00",
                "finished_at": "2026-11-15T12:15:00+00:00",
                "source": "rss",
            })
            db.append_vod_index({
                "topic_id": 0,
                "message_id": 301,
                "message_ids": [301, 302, 303],
                "streamer": "@Orphan",
                "topic_name": "@Orphan",
                "title": "Legacy Multi",
                "platform": "tiktok",
                "duration": "1:00:00",
                "size_mb": 1000,
                "recorded_at": "2026-12-01T10:00:00+00:00",
                "finished_at": "2026-12-01T11:00:00+00:00",
                "source": "legacy",
                "direct_url": "https://t.me/c/3708809644/301",
            })
            db.close()

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing.json"),
            })
            mod.INDEX.refresh_if_needed()

            all_res = mod.INDEX.search_vods("", sort="newest", offset=0, limit=2)
            self.assertEqual(all_res["total"], 3)
            self.assertEqual(len(all_res["results"]), 2)
            self.assertTrue(all_res["has_more"])
            self.assertEqual(all_res["archive"]["total_vods"], 3)
            self.assertEqual(len(all_res["facets"]["months"]), 3)

            # part_urls fuer channel direct_url & topic_display_name leer bei topic_id=0
            orphan = all_res["results"][0]
            self.assertEqual(orphan["topic_display_name"], "")
            self.assertEqual(orphan["part_urls"], [
                "https://t.me/c/3708809644/301",
                "https://t.me/c/3708809644/302",
                "https://t.me/c/3708809644/303",
            ])
            alice_row = mod.INDEX.search_vods("", streamer="alice")["results"][0]
            self.assertEqual(alice_row["topic_display_name"], "@Alice")

            # Multi-Plattform + Dauer + Größe
            multi_plat = mod.INDEX.search_vods("", platform="twitch,tiktok")
            self.assertEqual(multi_plat["total"], 2)
            self.assertEqual(mod.INDEX.search_vods("", dur="long")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", size="lg")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", source="legacy")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", mode="multi")["total"], 2)
            self.assertEqual(mod.INDEX.search_vods("", mode="unmapped")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("", month="2026-10")["total"], 1)

            for query, filters, ids in [
                ("platform:twitch", {"platform": "youtube"}, []),
                ("plat:twitch,youtube", {"platform": "youtube,tiktok"}, [201]),
                ("platform:twitch,youtube", {}, [201, 101]),
                ("source:sr", {"source": "rss"}, []),
                ("streamer:Alice", {"streamer": "bob"}, []),
                ("streamer:10", {"streamer": "alice"}, [101]),
                ("parts<1", {}, []), ("parts<=0", {}, []), ("parts=0", {}, []),
                ("parts:1 parts=2", {}, []), ("parts>=2 parts<3", {}, [101]),
                ("parts=2", {"parts_filter": "single"}, []),
            ]:
                with self.subTest(query=query, filters=filters):
                    rows = mod.INDEX.search_vods(query, **filters)["results"]
                    self.assertEqual([r["message_id"] for r in rows], ids)

            facets = mod.INDEX.search_vods(month="2026-10", source="rss")["facets"]
            self.assertEqual(facets["sources"], {"streamrecorder": 1, "rss": 0, "legacy": 0, "manual": 0})
            self.assertEqual([m["key"] for m in facets["months"]], ["2026-11"])
            req = SimpleNamespace(query={"q": "platform:twitch", "platform": "youtube", "format": "json"},
                                  headers={}, remote="127.0.0.1")
            export = asyncio.run(mod.handle_export(req))
            self.assertEqual(json.loads(export.text)["results"], [])
            feed = asyncio.run(mod.handle_filter_feed(req))
            self.assertNotIn("<item>", feed.text)

            # Streamer-Filter + Spotlight
            alice = mod.INDEX.search_vods("", streamer="alice")
            self.assertEqual(alice["total"], 1)
            self.assertIsNotNone(alice["spotlight"])
            self.assertEqual(alice["spotlight"]["topic_id"], 10)

            # Sortierung nach Teilen
            by_parts = mod.INDEX.search_vods("", sort="parts")
            self.assertEqual([r["parts"] for r in by_parts["results"]], [3, 2, 1])

            # Pagination Seite 2
            p2 = mod.INDEX.search_vods("", sort="newest", offset=2, limit=2)
            self.assertEqual(len(p2["results"]), 1)
            self.assertFalse(p2["has_more"])

    def test_topic_meta_operators_datemode_stats_unmapped_duplicates_and_export(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_archive_adv_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@alice_old": 10}})
            # Echter Telegram-Topic-Titel ueberschreibt Alias
            db.set_topic_title("-10099", 10, "Alice Live-Archiv")
            db.append_vod_index({
                "topic_id": 10,
                "message_id": 101,
                "message_ids": [101, 102],
                "streamer": "Alice",
                "topic_name": "@alice_old",
                "title": "Late Night GTA RP",
                "platform": "twitch",
                "duration": "2:00:00",
                "size_mb": 2000,
                "recorded_at": "2026-09-10T20:00:00+00:00",
                "finished_at": "2026-12-01T01:00:00+00:00",
                "source": "streamrecorder",
            })
            # Potenzielles Cross-Source-Duplikat aus legacy (ungemappt)
            db.append_vod_index({
                "topic_id": 0,
                "message_id": 501,
                "message_ids": [501],
                "streamer": "Alice",
                "topic_name": "Alice",
                "title": "Late Night GTA RP",
                "platform": "twitch",
                "duration": "2:01:00",
                "size_mb": 1950,
                "recorded_at": "2026-09-10T21:00:00+00:00",
                "finished_at": "2026-09-10T23:00:00+00:00",
                "source": "legacy",
                "direct_url": "https://t.me/c/3708809644/501",
            })
            db.append_vod_index({
                "topic_id": 0,
                "message_id": 601,
                "message_ids": [601],
                "streamer": "Bob",
                "topic_name": "Bob",
                "title": "Cooking Special",
                "platform": "youtube",
                "duration": "30:00",
                "size_mb": 400,
                "recorded_at": "2026-11-05T10:00:00+00:00",
                "finished_at": "2026-11-05T11:00:00+00:00",
                "source": "rss",
                "direct_url": "https://t.me/c/3708809644/601",
            })
            db.close()

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing.json"),
            })
            mod.INDEX.refresh_if_needed()

            # Echter Topic-Titel gewinnt vor Alias
            sr_res = mod.INDEX.search_vods("", source="streamrecorder")
            self.assertEqual(sr_res["results"][0]["topic_display_name"], "Alice Live-Archiv")
            # Quellen-Facetten bleiben auch bei aktivem source-Filter vollstaendig
            self.assertEqual(sr_res["facets"]["sources"], {"streamrecorder": 1, "rss": 1, "legacy": 1, "manual": 0})
            self.assertEqual(sr_res["archive"]["unmapped_count"], 2)

            # Erweiterte Suchoperatoren
            self.assertEqual(mod.INDEX.search_vods('"Late Night" -legacy')["total"], 1)
            self.assertEqual(mod.INDEX.search_vods('"Late Night" -source')["total"], 2)
            self.assertEqual(mod.INDEX.search_vods('platform:twitch parts>1')["total"], 1)
            self.assertEqual(mod.INDEX.search_vods('source:sr')["total"], 1)
            self.assertEqual(mod.INDEX.search_vods('streamer:bob')["total"], 1)
            self.assertEqual(mod.INDEX.search_vods('"Cooking Special" -bob')["total"], 0)

            # date_mode recorded vs uploaded
            self.assertEqual(mod.INDEX.search_vods("", month="2026-12", date_mode="recorded")["total"], 0)
            self.assertEqual(mod.INDEX.search_vods("", month="2026-12", date_mode="uploaded")["total"], 1)

            # Stats / Unmapped
            stats = mod.INDEX.get_stats()
            self.assertEqual(stats["archive"]["total_vods"], 3)
            self.assertEqual(stats["archive"]["unmapped_count"], 2)
            self.assertEqual(len(stats["platforms"]), 2)

            unmapped = mod.INDEX.get_unmapped_report()
            self.assertEqual(unmapped["total_unmapped_vods"], 2)
            alice_un = next(r for r in unmapped["results"] if r["key"] == "alice")
            self.assertIsNotNone(alice_un["suggested_topic"])
            self.assertEqual(alice_un["suggested_topic"]["topic_id"], 10)

            # CLI archive_tools: set-title + map-alias + unmapped + duplicates
            sys.path.insert(0, str(REPO_ROOT / "scripts"))
            import archive_tools  # noqa: E402
            db2 = StateDB(str(db_path))
            try:
                mapped = archive_tools.cmd_map_alias(db2, chat_id="-10099", alias="Alice", topic_id=10)
                self.assertEqual(mapped["updated_vods"], 1)
                archive_tools.cmd_set_title(db2, chat_id="-10099", topic_id=10, title="Alice Umbenannt")
                self.assertEqual(db2.load_topic_titles("-10099")["-10099"][10], "Alice Umbenannt")
                cli_dups = archive_tools.cmd_duplicates(db2)
                self.assertEqual(cli_dups["total_pairs"], 1)
            finally:
                db2.close()

            # Nach map-alias reload: nur noch 1 ungemapptes VOD (Bob)
            mod.INDEX.refresh_if_needed()
            self.assertEqual(mod.INDEX.get_unmapped_report()["total_unmapped_vods"], 1)

    def test_streamers_overview_includes_vod_and_empty_tracked_topics(self) -> None:
        with tempfile.TemporaryDirectory(prefix="vod_streamers_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10, "@Other_Name": 10, "@東京": 10, "@EmptyTracked": 30}})
            db.set_topic_title("-10099", 10, "Alice Archiv")
            db.append_vod_index({
                "topic_id": 10,
                "message_id": 101,
                "message_ids": [101, 102],
                "streamer": "@Alice",
                "topic_name": "@Alice",
                "title": "Stream 1",
                "platform": "twitch",
                "duration": "1:00:00",
                "size_mb": 1200,
                "recorded_at": "2026-11-10T20:00:00+00:00",
                "finished_at": "2026-11-10T21:00:00+00:00",
                "source": "streamrecorder",
            })
            db.append_vod_index({
                "topic_id": 0,
                "message_id": 201,
                "message_ids": [201],
                "streamer": "@Bob",
                "topic_name": "@Bob",
                "title": "Stream 2",
                "platform": "youtube",
                "duration": "30:00",
                "size_mb": 400,
                "recorded_at": "2026-12-01T12:00:00+00:00",
                "finished_at": "2026-12-01T12:30:00+00:00",
                "source": "rss",
            })
            db.close()

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing.json"),
            })
            mod.INDEX.refresh_if_needed()

            # Alle getrackten Streamer (inkl. Topic ohne VODs + ungemapptem VOD-Streamer)
            all_s = mod.INDEX.get_streamers()
            self.assertEqual(all_s["total"], 3)
            self.assertEqual([s["name"] for s in all_s["results"]], ["Alice Archiv", "@Bob", "@EmptyTracked"])
            alice = all_s["results"][0]
            self.assertEqual(alice["topic_id"], 10)
            self.assertEqual(alice["count"], 1)
            self.assertEqual(alice["multi_count"], 1)
            self.assertEqual(alice["platforms"], ["twitch"])
            empty = all_s["results"][2]
            self.assertEqual(empty["topic_id"], 30)
            self.assertEqual(empty["count"], 0)

            self.assertEqual(alice["duration_sec"], 3600)
            self.assertEqual(mod._pick_display_name(["@alice", "Alice TV"]), "Alice TV")
            for query in ("@other_name", "OTHERNAME", "othername Stream", "streamer:Other_Name"):
                self.assertEqual(mod.INDEX.search_vods(query)["total"], 1)
            self.assertEqual(mod.INDEX.get_streamers("OTHERNAME")["total"], 1)
            self.assertEqual(mod.INDEX.get_streamers("東京")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods("streamer:東京")["total"], 1)
            preview = mod._build_dynamic_og_meta(SimpleNamespace(query={"streamer": "Other_Name"}))
            self.assertIn("1 archivierte VODs", preview[1])
            self.assertEqual(mod.INDEX.get_streamers("30")["results"][0]["topic_id"], 30)

            # Feed, export and search consume the same parameters.
            params = {"mapping": "mapped", "parts": "multi", "min_minutes": "60", "max_minutes": "60"}
            kwargs = mod._extract_vod_filter_kwargs(SimpleNamespace(query=params))
            self.assertEqual(mod.INDEX.search_vods(**kwargs)["total"], 1)
            self.assertEqual(mod.INDEX.search_vods(mapping="mapped", parts_filter="single")["total"], 0)
            self.assertEqual(mod.INDEX.search_vods(mapping="unmapped", parts_filter="single")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods(max_minutes=29)["total"], 0)
            self.assertEqual(mod.INDEX.search_vods(min_minutes=61)["total"], 0)
            self.assertEqual(mod.INDEX.search_vods(mode="multi")["total"], 1)
            self.assertEqual(mod.INDEX.search_vods(mode="unmapped")["total"], 1)

            # Suchfilter & Sortierung
            filtered = mod.INDEX.get_streamers("twitch")
            self.assertEqual([s["name"] for s in filtered["results"]], ["Alice Archiv"])
            recent = mod.INDEX.get_streamers(sort="recent")
            self.assertEqual(recent["results"][0]["name"], "@Bob")
            by_size = mod.INDEX.get_streamers(sort="size")
            self.assertEqual(by_size["results"][0]["name"], "Alice Archiv")
            by_name = mod.INDEX.get_streamers(sort="name")
            self.assertEqual([s["name"] for s in by_name["results"]], ["@Bob", "@EmptyTracked", "Alice Archiv"])

            # Equal display names must retain distinct Telegram links.
            db = StateDB(str(db_path))
            db.set_topic_title("-10099", 30, "Alice Archiv")
            db.close()
            mod.INDEX.refresh_if_needed()
            same_name = mod.INDEX.get_streamers("Alice Archiv")["results"]
            self.assertEqual([(r["topic_id"], r["count"]) for r in same_name], [(10, 1), (30, 0)])

            # API-Endpoint Route ist registriert und Frontend-Assets sauber getrennt
            with mock.patch.object(mod.web, "Response", create=True, side_effect=lambda **kw: kw):
                page = asyncio.run(mod.handle_index(None))
            self.assertEqual(page["text"].count('data-mode="'), 4)
            for mode in ("all", "streamers", "favorites", "stats"):
                self.assertIn(f'data-mode="{mode}"', page["text"])
            self.assertIn('/static/styles.css', page["text"])
            self.assertIn('/static/app.js', page["text"])
            app_js_text = (mod.STATIC_DIR / "app.js").read_text(encoding="utf-8")
            self.assertIn('/api/streamers', app_js_text)

    def test_dynamic_facets_and_minimal_filter_relaxation(self) -> None:
        mod = self._profile_archive()
        search = mod.INDEX.search_vods
        result = search(platform="twitch", source="rss", today="2026-03-03")
        self.assertEqual(result["total"], 0)
        self.assertEqual({tuple(a["remove"]): a["count"] for a in result["alternatives"]},
                         {("source",): 2, ("platform",): 1})
        facets = result["facets"]
        self.assertEqual({p["id"]: p["count"] for p in facets["platforms"]}, {"twitch": 0, "youtube": 1})
        self.assertEqual(facets["sources"]["streamrecorder"], 2)
        self.assertEqual(facets["totals"]["dur"], 0)
        result = search("platform:twitch", platform="youtube", size="lg")
        self.assertEqual(result["alternatives"], [{"remove": ("platform", "size"), "count": 2}])
        self.assertFalse(search("definitelynomatch", parts_filter="multi")["alternatives"])

        facets = search(streamer="topic:10", today="2026-03-03", dur="short")["facets"]
        self.assertEqual(facets["dur"], {"short": 1, "long": 1})
        self.assertEqual(facets["size"], {"sm": 1})
        self.assertEqual(facets["parts"], {"single": 1})
        self.assertEqual(facets["mapping"], {"mapped": 1})
        self.assertEqual(facets["range"], {"1d": 1, "7d": 1, "30d": 1, "90d": 1})
        self.assertEqual({s["id"]: s["count"] for s in facets["streamers"]},
                         {"topic:10": 1, "topic:20": 0, "user:alice": 1})
        self.assertEqual(search(min_minutes=150)["facets"]["dur"], {"long": 1, "short": 2, "med": 1})

    def test_fuzzy_search_respects_operators_and_filters(self) -> None:
        mod = self._profile_archive()
        for fts in (True, False):
            with mock.patch.object(mod.INDEX, "_fts_available", fts):
                search = mod.INDEX.search_vods
                self.assertEqual(search("Alcie")["total"], 4)
                self.assertEqual(search("Alcie", source="rss")["total"], 1)
                self.assertEqual(search("Alice")["similar"], [])
                self.assertEqual(search("NgihtOwl")["similar"], ["Alice"])
                self.assertEqual(search("NgihtOwl")["total"], 2)
                for q in ('"Alcie"', 'streamer:Alcie', 'Alcie -abc', 'Alc', '1234'):
                    self.assertEqual(search(q)["total"], 0, q)
        self.assertEqual(mod.INDEX.get_streamers("NgihtOwl")["results"][0]["id"], "topic:10")

    def test_multi_streamer_profile_feeds_and_export(self) -> None:
        mod = self._profile_archive()
        search = mod.INDEX.search_vods
        selection = "topic:10,user:alice"
        self.assertEqual(search(streamer=selection)["total"], 3)
        self.assertEqual(search(streamer="NightOwl,Second")["total"], 3)
        self.assertEqual(search("streamer:Second", streamer=selection)["total"], 0)
        self.assertEqual(search(streamer=selection, parts_filter="multi")["total"], 1)
        self.assertEqual(search(streamer="topic:20")["total"], 1)
        self.assertEqual(search(profile="user:alice")["total"], 1)
        self.assertEqual(search(profile="topic:30")["profile"]["count"], 0)
        self.assertIsNone(search(profile="topic:999")["profile"])
        self.assertEqual(search(profile="topic:999")["total"], 0)
        data = search("Morning", profile="topic:10")
        self.assertEqual(data["total"], 1)
        profile = data["profile"]
        self.assertEqual(profile["count"], 2)
        self.assertEqual(profile["duration_sec"], 11400)
        self.assertEqual(profile["first_recording"], "2026-01-01")
        self.assertEqual(profile["last_recording"], "2026-03-03")
        self.assertEqual(profile["activity"], {"2026-01-01": 1, "2026-03-03": 1})
        self.assertEqual(profile["platform_counts"], {"twitch": 1, "youtube": 1})
        for params, total in [({"profile": "topic:10"}, 2), ({"streamer": selection}, 3)]:
            req = SimpleNamespace(query={**params, "format": "json"}, headers={}, remote="127.0.0.1")
            export = asyncio.run(mod.handle_export(req))
            self.assertEqual(json.loads(export.text)["exported"], total)
            feed = asyncio.run(mod.handle_filter_feed(req))
            self.assertEqual(feed.text.count("<item>"), total)
            self.assertNotIn("Other Show", feed.text)
            self.assertIn("Alice", mod._build_dynamic_og_meta(req)[0])

    def _profile_archive(self):
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        path = str(Path(tmpdir.name) / "state.db")
        db = StateDB(path)
        db.save_topics({"-10099": {"NightOwl": 10, "Second": 20, "Empty": 30}})
        for tid in (10, 20):
            db.set_topic_title("-10099", tid, "Alice")
        for mid, tid, title, day, duration, platform, source in [
            (101, 10, "Morning Show", "2026-03-03", "10:00", "twitch", "streamrecorder"),
            (102, 10, "Evening Show", "2026-01-01", "3:00:00", "youtube", "rss"),
            (201, 20, "Other Show", "2026-02-02", "1:00:00", "twitch", "streamrecorder"),
            (301, 0, "Legacy Show", "2026-03-02", "20:00", "youtube", "legacy"),
        ]:
            db.append_vod_index({
                "topic_id": tid, "message_id": mid, "message_ids": [102, 103] if mid == 102 else [mid],
                "streamer": "Alice", "title": title, "recorded_at": day, "finished_at": day,
                "duration": duration, "size_mb": 100, "platform": platform, "source": source,
                "direct_url": "" if tid else "https://t.me/c/99/301",
            })
        db.close()
        mod = _load_topic_search({"FORUM_CHAT_ID": "-10099", "STATE_DB_FILE": path})
        mod.INDEX.refresh_if_needed()
        return mod

    def test_search_rev_skips_reload_on_unrelated_writes_and_security_headers(self) -> None:
        with tempfile.TemporaryDirectory(prefix="topic_search_rev_") as tmpdir:
            base = Path(tmpdir)
            db_path = base / "state.db"
            db = StateDB(str(db_path))
            db.save_topics({"-10099": {"@Alice": 10}})
            rev_before = db._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'search_rev'"
            ).fetchone()[0]

            mod = _load_topic_search({
                "FORUM_CHAT_ID": "-10099",
                "STATE_DB_FILE": str(db_path),
                "TOPICS_CACHE_FILE": str(base / "missing.json"),
                "VOD_INDEX_FILE": str(base / "missing.jsonl"),
                "JOBS_FILE": str(base / "missing.json"),
            })
            mod.INDEX.refresh_if_needed()
            self.assertEqual(mod.INDEX._db_search_rev, rev_before)

            # Unabhaengiger Write (Session) darf search_rev nicht erhoehen
            db.save_sessions({"sid-1": {"user": "@tester", "created_at": 1.0, "expires_at": 9999999999.0}})
            rev_after_session = db._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'search_rev'"
            ).fetchone()[0]
            self.assertEqual(rev_after_session, rev_before)

            # Relevanter Write (vod_index) erhoeht search_rev und wird beim Refresh sichtbar
            db.append_vod_index({
                "key": "streamrecorder:rev-1",
                "job_id": "rev-1",
                "forum_chat_id": "-10099",
                "topic_id": 10,
                "message_id": 501,
                "streamer": "@Alice",
                "topic_name": "@Alice",
                "title": "New Rev VOD",
                "platform": "twitch",
                "finished_at": "2026-12-20T10:00:00+00:00",
                "source": "streamrecorder",
            })
            rev_after_vod = db._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'search_rev'"
            ).fetchone()[0]
            self.assertNotEqual(rev_after_vod, rev_before)
            db.close()

            mod.INDEX._db_sig = None  # Force re-check
            mod.INDEX.refresh_if_needed()
            self.assertEqual(mod.INDEX._db_search_rev, rev_after_vod)
            self.assertEqual(mod.INDEX._total_indexed_vods, 1)

            # Security-Header Middleware
            resp = asyncio.run(
                mod._security_headers_middleware(
                    None,
                    lambda req: asyncio.sleep(0, result=mod.web.Response(text="ok")),
                )
            )
            self.assertEqual(resp.headers.get("X-Content-Type-Options"), "nosniff")
            self.assertEqual(resp.headers.get("X-Frame-Options"), "SAMEORIGIN")
            self.assertIn("Referrer-Policy", resp.headers)

            # Dynamische OG-Tags fuer geteilte Streamer-Links
            req_og = SimpleNamespace(path="/search", query={"streamer": "@Alice"}, headers={})
            og_resp = asyncio.run(mod.handle_index(req_og))
            self.assertIn("RippersArchiv · @Alice", og_resp.text)
            self.assertIn("1 archivierte VODs von @Alice", og_resp.text)

            # ETag & 304 Not Modified + Gzip fuer /api/vods
            big_payload = ("x" * 2048).encode("utf-8")
            api_req = SimpleNamespace(
                method="GET",
                path="/api/vods",
                path_qs="/api/vods?q=test",
                headers={"Accept-Encoding": "gzip"},
            )
            r1 = asyncio.run(
                mod._security_headers_middleware(
                    api_req,
                    lambda req: asyncio.sleep(0, result=mod.web.Response(body=big_payload)),
                )
            )
            etag = r1.headers.get("ETag")
            self.assertTrue(etag)
            self.assertEqual(r1.headers.get("Content-Encoding"), "gzip")
            self.assertLess(len(r1.body), len(big_payload))

            api_req_304 = SimpleNamespace(
                method="GET",
                path="/api/vods",
                path_qs="/api/vods?q=test",
                headers={"If-None-Match": etag},
            )
            r2 = asyncio.run(
                mod._security_headers_middleware(
                    api_req_304,
                    lambda req: asyncio.sleep(0, result=mod.web.Response(body=big_payload)),
                )
            )
            self.assertEqual(r2.status, 304)

            # Rate-Limit fuer /api/export
            mod._EXPORT_RATE_LIMIT.clear()
            exp_req = SimpleNamespace(query={"format": "json"}, headers={}, remote="10.9.9.9")
            for _ in range(mod.EXPORT_RATE_LIMIT_MAX_REQUESTS):
                er = asyncio.run(mod.handle_export(exp_req))
                self.assertEqual(er.status, 200)
            er_blocked = asyncio.run(mod.handle_export(exp_req))
            self.assertEqual(er_blocked.status, 429)

    def test_platform_exclusion_stats_identity_and_snapshot_caches(self) -> None:
        mod = self._profile_archive()
        search = mod.INDEX.search_vods

        # Query operator -platform: and sidebar exclude_platform=
        self.assertEqual(search("-platform:twitch")["total"], 2)
        self.assertEqual(search("-plat:twitch,youtube")["total"], 0)
        excl = search(exclude_platform="twitch", today="2026-03-03")
        self.assertEqual(excl["total"], 2)
        self.assertEqual(excl["exclude_platform"], "twitch")
        # Excluded platform still keeps its dynamic facet count
        self.assertEqual({p["id"]: p["count"] for p in excl["facets"]["platforms"]}, {"twitch": 2, "youtube": 2})

        # Zero-result alternative suggests removing exclude_platform
        conflict = search(platform="twitch", exclude_platform="twitch", today="2026-03-03")
        self.assertEqual(conflict["total"], 0)
        self.assertEqual({tuple(a["remove"]): a["count"] for a in conflict["alternatives"]},
                         {("exclude_platform",): 2, ("platform",): 2})

        # Export & RSS respect exclude_platform
        req = SimpleNamespace(query={"exclude_platform": "twitch", "format": "json"}, headers={}, remote="127.0.0.1")
        export = asyncio.run(mod.handle_export(req))
        self.assertEqual(json.loads(export.text)["exported"], 2)
        feed = asyncio.run(mod.handle_filter_feed(req))
        self.assertEqual(feed.text.count("<item>"), 2)
        self.assertIn("ohne twitch", feed.text)

        # Stats top_streamers preserves distinct streamer_id for same-name topics
        stats = mod.INDEX.get_stats()
        top_ids = {s["id"]: s["count"] for s in stats["top_streamers"]}
        self.assertEqual(top_ids, {"topic:10": 2, "topic:20": 1, "user:alice": 1})
        self.assertTrue(stats["rev"])

        # Snapshot caches return cached objects and clear on reload
        self.assertIs(mod.INDEX.get_stats(), stats)
        unmapped = mod.INDEX.get_unmapped_report()
        self.assertIs(mod.INDEX.get_unmapped_report(), unmapped)
        first = search(exclude_platform="twitch", today="2026-03-03")
        self.assertIs(first, excl)
        self.assertTrue(first["rev"])

        mod.INDEX._clear_snapshot_caches()
        self.assertIsNot(mod.INDEX.get_stats(), stats)

    def test_http_routes_with_aiohttp_client(self) -> None:
        try:
            from aiohttp.test_utils import TestClient, TestServer
        except Exception:
            self.skipTest("aiohttp.test_utils not installed")
        import xml.etree.ElementTree as ET

        mod = self._profile_archive()

        async def _check() -> None:
            async with TestClient(TestServer(mod.create_app())) as client:
                for prefix in ("", "/search"):
                    h = await client.get(prefix + "/health")
                    self.assertEqual(h.status, 200)
                    h_doc = await h.json()
                    self.assertEqual(h_doc["status"], "ok")
                    self.assertTrue(h_doc["rev"])

                    r_idx = await client.get(prefix + "/?profile=topic:10")
                    self.assertEqual(r_idx.status, 200)
                    self.assertIn("RippersArchiv · Alice", await r_idx.text())

                    r_vods = await client.get(prefix + "/api/vods?exclude_platform=twitch")
                    self.assertEqual(r_vods.status, 200)
                    v_doc = await r_vods.json()
                    self.assertEqual(v_doc["total"], 2)
                    self.assertEqual(v_doc["rev"], h_doc["rev"])

                    r_stats = await client.get(prefix + "/api/stats")
                    self.assertEqual(r_stats.status, 200)
                    s_doc = await r_stats.json()
                    self.assertEqual(len(s_doc["top_streamers"]), 3)

                    r_feed = await client.get(prefix + "/feed/filter.xml?exclude_platform=youtube")
                    self.assertEqual(r_feed.status, 200)
                    xml_root = ET.fromstring(await r_feed.text())
                    self.assertEqual(len(xml_root.findall("./channel/item")), 2)

        asyncio.run(_check())

    def test_topic_merge_redirects_profiles_feeds_and_og(self) -> None:
        tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(tmpdir.cleanup)
        path = str(Path(tmpdir.name) / "state.db")
        db = StateDB(path)
        db.save_topics({"-10099": {"@Alice": 99, "NightOwl": 99}})
        db.set_topic_title("-10099", 99, "Alice Unified")
        db.record_topic_redirects("-10099", [10, 20], 99)
        db.append_vod_index({
            "topic_id": 99, "message_id": 501, "message_ids": [501],
            "streamer": "Alice", "title": "Merged Show", "recorded_at": "2026-03-03",
            "finished_at": "2026-03-03", "duration": "1:00:00", "size_mb": 500,
            "platform": "twitch", "source": "streamrecorder",
        })
        db.close()

        mod = _load_topic_search({"FORUM_CHAT_ID": "-10099", "STATE_DB_FILE": path})
        mod.INDEX.refresh_if_needed()

        # Profile, topic_id and streamer=topic:10 all resolve transparently to 99
        prof = mod.INDEX.search_vods(profile="topic:10")
        self.assertEqual(prof["total"], 1)
        self.assertEqual(prof["profile"]["id"], "topic:99")
        self.assertEqual(prof["redirect"]["from_topic_id"], 10)
        self.assertEqual(prof["redirect"]["to_topic_id"], 99)
        self.assertEqual(prof["redirects"], {"10": 99, "20": 99})

        by_tid = mod.INDEX.search_vods(topic_id="20")
        self.assertEqual(by_tid["total"], 1)
        self.assertEqual(by_tid["redirect"]["to_topic_id"], 99)
        self.assertEqual(mod.INDEX.search_vods(streamer="topic:10")["total"], 1)

        # Dynamic OG metadata resolves redirected profile & topic_id
        og = mod._build_dynamic_og_meta(SimpleNamespace(query={"profile": "topic:10"}))
        self.assertIn("Alice Unified", og[0])
        self.assertIn("profile=topic%3A99", og[2])

        # RSS feed /feed/10.xml returns 301 redirect to /feed/99.xml
        for path_in, expected_loc in [("/feed/10.xml", "/feed/99.xml"), ("/search/feed/20.xml", "/search/feed/99.xml")]:
            req = SimpleNamespace(path=path_in, match_info={"topic_id": path_in.rsplit("/", 1)[-1].split(".")[0]})
            resp = asyncio.run(mod.handle_topic_feed(req))
            self.assertEqual(resp.status, 301)
            self.assertEqual(resp.headers.get("Location"), expected_loc)


if __name__ == "__main__":
    unittest.main()
