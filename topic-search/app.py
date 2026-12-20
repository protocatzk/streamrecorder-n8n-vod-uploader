import asyncio
import json
import logging
import os
import re
import sqlite3
from datetime import datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("topic_search")

PORT = int(os.getenv("PORT", "8081"))
CHANNEL_USERNAME = os.getenv("TELEGRAM_CHANNEL_USERNAME", "RippersArchiv").strip().lstrip("@")
FORUM_CHAT_ID = os.getenv("FORUM_CHAT_ID", "-1004489497092").strip()
TOPICS_CACHE_FILE = os.getenv("TOPICS_CACHE_FILE", "/data/topics_cache.json")
VOD_INDEX_FILE = os.getenv("VOD_INDEX_FILE", "/data/state/vod_index.jsonl")
JOBS_FILE = os.getenv("JOBS_FILE", "/data/state/jobs.json")
STATE_DB_FILE = os.getenv("STATE_DB_FILE", "/data/state/state.db")
REFRESH_INTERVAL_SECONDS = max(2, int(os.getenv("REFRESH_INTERVAL_SECONDS", "10")))
SCHEMA_VERSION = 1
MAX_VODS_PER_TOPIC = max(1, int(os.getenv("MAX_VODS_PER_TOPIC", "3")))

STATIC_DIR = Path(__file__).resolve().parent / "static"


def normalize_key(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "", str(text or "")).lower()


def build_topic_url(topic_id: int) -> str:
    if CHANNEL_USERNAME:
        return f"https://t.me/{CHANNEL_USERNAME}/{topic_id}"
    chat_num = FORUM_CHAT_ID[4:] if FORUM_CHAT_ID.startswith("-100") else FORUM_CHAT_ID.lstrip("-")
    return f"https://t.me/c/{chat_num}/{topic_id}"


def build_vod_url(topic_id: int, message_id: int) -> str:
    return f"{build_topic_url(topic_id)}/{message_id}"


def _pick_display_name(aliases: list[str]) -> str:
    handles = [a for a in aliases if a.startswith("@")]
    if handles:
        return handles[0]
    return sorted(aliases, key=lambda x: (len(x), x.lower()))[0]


def _clean_display_aliases(display_name: str, aliases: list[str]) -> list[str]:
    """Entfernt den Haupttitel sowie normalisierte Duplikate aus der Alias-Anzeige."""
    seen: set[str] = {normalize_key(display_name)}
    cleaned: list[str] = []
    for alias in aliases:
        norm = normalize_key(alias)
        if not norm or norm in seen:
            continue
        seen.add(norm)
        cleaned.append(alias)
    return cleaned


def _iso_to_epoch(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _iso_to_date_str(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except Exception:
        return ""


def _build_fts_query(raw_query: str) -> str:
    """Baut eine sichere FTS5-MATCH-Query (Praefixsuche, kein Syntax-Injection-Risiko)."""
    tokens = re.findall(r"[a-zA-Z0-9äöüÄÖÜß_]+", str(raw_query or ""))
    if not tokens:
        return ""
    parts = [f'"{tok}"*' for tok in tokens[:10]]
    return " AND ".join(parts)


def _format_rfc822(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return format_datetime(dt)
    except Exception:
        return ""


def build_rss_xml(
    *,
    title: str,
    link: str,
    description: str,
    items: list[dict[str, Any]],
) -> str:
    """Erzeugt einen validen RSS-2.0-XML-Feed fuer ein Topic oder die neuesten Uploads."""
    xml_items: list[str] = []
    for item in items:
        item_title = xml_escape(str(item.get("title") or "VOD"))
        item_url = xml_escape(str(item.get("url") or link))
        meta_parts: list[str] = []
        if item.get("streamer"):
            meta_parts.append(str(item["streamer"]))
        if item.get("platform"):
            meta_parts.append(str(item["platform"]))
        if item.get("duration") and str(item["duration"]).upper() != "N/A":
            meta_parts.append(str(item["duration"]))
        if item.get("size_mb"):
            meta_parts.append(f"{item['size_mb']} MB")
        if item.get("parts") and int(item["parts"]) > 1:
            meta_parts.append(f"{item['parts']} Teile")
        item_desc = xml_escape(" · ".join(meta_parts) or "Archiviertes VOD")
        pub_raw = item.get("recorded_at") or item.get("finished_at") or ""
        pub_rfc = _format_rfc822(pub_raw)
        pub_tag = f"\n      <pubDate>{xml_escape(pub_rfc)}</pubDate>" if pub_rfc else ""
        guid_val = xml_escape(str(item.get("url") or f"{item.get('topic_id')}:{item.get('message_id')}"))
        xml_items.append(
            f"""    <item>
      <title>{item_title}</title>
      <link>{item_url}</link>
      <guid isPermaLink="true">{guid_val}</guid>
      <description>{item_desc}</description>{pub_tag}
    </item>"""
        )
    joined_items = "\n".join(xml_items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(title)}</title>\n"
        f"    <link>{xml_escape(link)}</link>\n"
        f"    <description>{xml_escape(description)}</description>\n"
        f"{joined_items}\n"
        "  </channel>\n"
        "</rss>\n"
    )


class SearchIndex:
    def __init__(self) -> None:
        self._topics_mtime: float | None = None
        self._index_mtime: float | None = None
        self._jobs_mtime: float | None = None
        self._db_sig: tuple[float, float] | None = None
        self._topics: dict[int, dict[str, Any]] = {}
        self._vods_by_topic: dict[int, list[dict[str, Any]]] = {}
        self._all_vods: list[dict[str, Any]] = []
        self._platforms: list[str] = []
        self._fts_available: bool = False
        self._total_indexed_vods: int = 0
        self._source: str = "files"

    def _file_mtime(self, path: str) -> float | None:
        try:
            return os.stat(path).st_mtime
        except OSError:
            return None

    def _db_signature(self, path: str) -> tuple[float, float] | None:
        try:
            st = os.stat(path)
            return (st.st_mtime, float(st.st_size))
        except OSError:
            return None

    def refresh_if_needed(self) -> None:
        db_sig = self._db_signature(STATE_DB_FILE)
        if db_sig is not None:
            if db_sig != self._db_sig:
                if self._load_from_sqlite(STATE_DB_FILE):
                    self._db_sig = db_sig
                    self._source = "sqlite"
                    return
        self._source = "files"
        t_mtime = self._file_mtime(TOPICS_CACHE_FILE)
        if t_mtime != self._topics_mtime:
            self._load_topics()
            self._topics_mtime = t_mtime

        i_mtime = self._file_mtime(VOD_INDEX_FILE)
        j_mtime = self._file_mtime(JOBS_FILE)
        if i_mtime != self._index_mtime or j_mtime != self._jobs_mtime:
            self._load_vods()
            self._index_mtime = i_mtime
            self._jobs_mtime = j_mtime

    def _build_topics_map(self, chat_map: dict[str, Any]) -> dict[int, dict[str, Any]]:
        grouped: dict[int, list[str]] = {}
        for alias, tid in chat_map.items():
            if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                grouped.setdefault(tid, []).append(str(alias).strip())

        topics: dict[int, dict[str, Any]] = {}
        for tid, aliases in grouped.items():
            unique_aliases = list(dict.fromkeys(a for a in aliases if a))
            if not unique_aliases:
                continue
            display_name = _pick_display_name(unique_aliases)
            topics[tid] = {
                "topic_id": tid,
                "display_name": display_name,
                "aliases": _clean_display_aliases(display_name, unique_aliases),
                "norm_aliases": [(a.lower(), normalize_key(a)) for a in unique_aliases],
                "topic_url": build_topic_url(tid),
            }
        return topics

    def _load_from_sqlite(self, db_path: str) -> bool:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row

            # 1. Topics
            topic_rows = conn.execute(
                "SELECT chat_id, alias, topic_id FROM topics"
            ).fetchall()
            by_chat: dict[str, dict[str, int]] = {}
            for row in topic_rows:
                by_chat.setdefault(str(row["chat_id"]), {})[str(row["alias"])] = int(row["topic_id"])
            chat_map = by_chat.get(FORUM_CHAT_ID)
            if not chat_map and by_chat:
                chat_map = next(iter(by_chat.values()))
            topics = self._build_topics_map(chat_map or {})

            # 2. VODs (vod_index + laufende/noch nicht abgeschlossene jobs)
            by_topic: dict[int, dict[int, dict[str, Any]]] = {}
            unmapped_vods: dict[int, dict[str, Any]] = {}

            def add_entry(topic_id: int, message_id: int, item: dict[str, Any]) -> None:
                if message_id <= 0:
                    return
                if topic_id > 0:
                    by_topic.setdefault(topic_id, {})[message_id] = item
                else:
                    unmapped_vods[message_id] = item

            for row in conn.execute("SELECT * FROM vod_index").fetchall():
                tid = int(row["topic_id"])
                mid = int(row["message_id"])
                try:
                    mids = json.loads(row["message_ids_json"] or "[]")
                except json.JSONDecodeError:
                    mids = []
                topic_meta = topics.get(tid) or {}
                direct_url = (row["direct_url"] if "direct_url" in row.keys() else "") or ""
                vod_url = direct_url or build_vod_url(tid, mid)
                add_entry(
                    tid,
                    mid,
                    {
                        "topic_id": tid,
                        "topic_name": row["topic_name"] or topic_meta.get("display_name") or (row["streamer"] or ""),
                        "topic_url": build_topic_url(tid) if tid > 0 else vod_url,
                        "message_id": mid,
                        "url": vod_url,
                        "title": row["title"] or "VOD",
                        "streamer": row["streamer"] or topic_meta.get("display_name") or "",
                        "platform": row["platform"] or "",
                        "duration": row["duration"] or "",
                        "size_mb": row["size_mb"],
                        "recorded_at": row["recorded_at"] or "",
                        "finished_at": row["finished_at"] or "",
                        "parts": len(mids) or 1,
                    },
                )

            for row in conn.execute(
                "SELECT payload_json, forum_message_ids_json, topic_id, created_at, updated_at FROM jobs WHERE topic_id IS NOT NULL"
            ).fetchall():
                tid = row["topic_id"]
                try:
                    mids = json.loads(row["forum_message_ids_json"] or "[]")
                    payload = json.loads(row["payload_json"] or "{}")
                except json.JSONDecodeError:
                    continue
                if isinstance(tid, int) and mids and isinstance(mids[0], int):
                    mid = mids[0]
                    topic_meta = topics.get(tid) or {}
                    add_entry(
                        tid,
                        mid,
                        {
                            "topic_id": tid,
                            "topic_name": topic_meta.get("display_name") or payload.get("streamer") or "",
                            "topic_url": build_topic_url(tid),
                            "message_id": mid,
                            "url": build_vod_url(tid, mid),
                            "title": payload.get("title") or "VOD",
                            "streamer": payload.get("streamer") or "",
                            "platform": payload.get("platform") or "",
                            "duration": payload.get("duration") or "",
                            "size_mb": payload.get("filesize_mb"),
                            "recorded_at": payload.get("recorded_at") or "",
                            "finished_at": row["updated_at"] or row["created_at"] or "",
                            "parts": len(mids),
                        },
                    )

            # Pruefen, ob FTS5-Tabelle existiert (read-only)
            fts_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vod_index_fts'"
            ).fetchone()
            fts_available = fts_row is not None

            sorted_by_topic: dict[int, list[dict[str, Any]]] = {}
            all_vods: list[dict[str, Any]] = []
            platforms_set: set[str] = set()
            total = 0
            for tid, items_map in by_topic.items():
                items = sorted(
                    items_map.values(),
                    key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                    reverse=True,
                )
                sorted_by_topic[tid] = items
                all_vods.extend(items)
                for it in items:
                    plat = str(it.get("platform") or "").strip().lower()
                    if plat:
                        platforms_set.add(plat)
                total += len(items)

            all_vods.extend(unmapped_vods.values())
            for it in unmapped_vods.values():
                plat = str(it.get("platform") or "").strip().lower()
                if plat:
                    platforms_set.add(plat)
            total += len(unmapped_vods)

            all_vods.sort(
                key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                reverse=True,
            )

            # Atomarer Swap der fertigen Snapshots im Speicher.
            self._topics = topics
            self._vods_by_topic = sorted_by_topic
            self._all_vods = all_vods
            self._platforms = sorted(platforms_set)
            self._fts_available = fts_available
            self._total_indexed_vods = total
            logger.info(
                "SQLite-Index aktualisiert: %d Topics, %d VODs (FTS5=%s).",
                len(topics),
                total,
                fts_available,
            )
            return True
        except Exception as exc:
            logger.warning("Konnte SQLite-Index %s nicht lesen (Fallback auf Dateien): %s", db_path, exc)
            return False
        finally:
            if conn is not None:
                conn.close()

    def _load_topics(self) -> None:
        if not os.path.exists(TOPICS_CACHE_FILE):
            self._topics = {}
            return
        try:
            with open(TOPICS_CACHE_FILE, "r", encoding="utf-8") as fh:
                raw = json.load(fh)
        except Exception as exc:
            logger.warning("Konnte topics_cache.json nicht laden: %s", exc)
            return

        chat_map = raw.get(FORUM_CHAT_ID)
        if not isinstance(chat_map, dict) and raw:
            # Fallback auf ersten Chat-Eintrag, falls FORUM_CHAT_ID abweicht
            first_val = next(iter(raw.values()))
            if isinstance(first_val, dict):
                chat_map = first_val

        topics_dict = self._build_topics_map(chat_map if isinstance(chat_map, dict) else {})
        self._topics = topics_dict
        logger.info("Topic-Index aktualisiert: %d Topics geladen.", len(self._topics))

    def _load_vods(self) -> None:
        by_topic: dict[int, dict[int, dict[str, Any]]] = {}

        def add_entry(topic_id: int, message_id: int, item: dict[str, Any]) -> None:
            if topic_id <= 0 or message_id <= 0:
                return
            topic_bucket = by_topic.setdefault(topic_id, {})
            topic_bucket[message_id] = item

        if os.path.exists(VOD_INDEX_FILE):
            try:
                with open(VOD_INDEX_FILE, "r", encoding="utf-8") as fh:
                    for line in fh:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            row = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        tid = row.get("topic_id")
                        msg_id = row.get("message_id")
                        if not tid or not msg_id:
                            mids = row.get("forum_message_ids") or row.get("message_ids") or []
                            msg_id = mids[0] if mids else None
                        if isinstance(tid, int) and isinstance(msg_id, int):
                            add_entry(
                                tid,
                                msg_id,
                                {
                                    "message_id": msg_id,
                                    "url": build_vod_url(tid, msg_id),
                                    "title": row.get("title") or "VOD",
                                    "streamer": row.get("streamer") or "",
                                    "platform": row.get("platform") or "",
                                    "duration": row.get("duration") or "",
                                    "size_mb": row.get("size_mb"),
                                    "recorded_at": row.get("recorded_at") or "",
                                    "finished_at": row.get("finished_at") or row.get("updated_at") or "",
                                    "parts": len(row.get("message_ids") or []) or 1,
                                },
                            )
            except Exception as exc:
                logger.warning("Konnte vod_index.jsonl nicht lesen: %s", exc)

        if os.path.exists(JOBS_FILE):
            try:
                with open(JOBS_FILE, "r", encoding="utf-8") as fh:
                    jobs_raw = json.load(fh)
                jobs = jobs_raw.get("jobs", jobs_raw) if isinstance(jobs_raw, dict) else {}
                if isinstance(jobs, dict):
                    for job in jobs.values():
                        if not isinstance(job, dict):
                            continue
                        tid = job.get("topic_id")
                        mids = job.get("forum_message_ids") or []
                        if isinstance(tid, int) and mids and isinstance(mids[0], int):
                            msg_id = mids[0]
                            payload = job.get("payload") or {}
                            add_entry(
                                tid,
                                msg_id,
                                {
                                    "message_id": msg_id,
                                    "url": build_vod_url(tid, msg_id),
                                    "title": payload.get("title") or job.get("title") or "VOD",
                                    "streamer": payload.get("streamer") or "",
                                    "platform": payload.get("platform") or "",
                                    "duration": payload.get("duration") or "",
                                    "size_mb": payload.get("filesize_mb"),
                                    "recorded_at": payload.get("recorded_at") or "",
                                    "finished_at": job.get("updated_at") or job.get("created_at") or "",
                                    "parts": len(mids),
                                },
                            )
            except Exception as exc:
                logger.warning("Konnte jobs.json nicht lesen: %s", exc)

        sorted_by_topic: dict[int, list[dict[str, Any]]] = {}
        all_vods: list[dict[str, Any]] = []
        platforms_set: set[str] = set()
        total = 0
        for tid, items_map in by_topic.items():
            topic_meta = self._topics.get(tid) or {}
            enriched: list[dict[str, Any]] = []
            for item in items_map.values():
                entry = dict(item)
                entry.setdefault("topic_id", tid)
                entry.setdefault("topic_name", topic_meta.get("display_name") or entry.get("streamer") or "")
                entry.setdefault("topic_url", build_topic_url(tid))
                enriched.append(entry)
                plat = str(entry.get("platform") or "").strip().lower()
                if plat:
                    platforms_set.add(plat)
            items = sorted(
                enriched,
                key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                reverse=True,
            )
            sorted_by_topic[tid] = items
            all_vods.extend(items)
            total += len(items)

        all_vods.sort(
            key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
            reverse=True,
        )

        self._vods_by_topic = sorted_by_topic
        self._all_vods = all_vods
        self._platforms = sorted(platforms_set)
        self._fts_available = False
        self._total_indexed_vods = total

    @staticmethod
    def _matches_filters(
        item: dict[str, Any],
        *,
        platform: str = "",
        date_from: str = "",
        date_to: str = "",
    ) -> bool:
        if platform:
            if str(item.get("platform") or "").strip().lower() != platform.strip().lower():
                return False
        if date_from or date_to:
            item_date = _iso_to_date_str(item.get("recorded_at") or item.get("finished_at") or "")
            if not item_date:
                return False
            if date_from and item_date < date_from:
                return False
            if date_to and item_date > date_to:
                return False
        return True

    def _query_vods_fts(
        self,
        query: str,
        *,
        platform: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]] | None:
        fts_query = _build_fts_query(query)
        if not fts_query or not self._fts_available or not os.path.exists(STATE_DB_FILE):
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{STATE_DB_FILE}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT v.*, bm25(vod_index_fts) AS rank
                FROM vod_index_fts f
                JOIN vod_index v ON v.id = f.rowid
                WHERE vod_index_fts MATCH ?
                ORDER BY rank ASC, v.finished_at DESC, v.id DESC
                LIMIT ?
                """,
                (fts_query, max(limit * 4, 100)),
            ).fetchall()
            results: list[dict[str, Any]] = []
            for row in rows:
                tid = int(row["topic_id"])
                mid = int(row["message_id"])
                try:
                    mids = json.loads(row["message_ids_json"] or "[]")
                except json.JSONDecodeError:
                    mids = []
                topic_meta = self._topics.get(tid) or {}
                direct_url = (row["direct_url"] if "direct_url" in row.keys() else "") or ""
                vod_url = direct_url or build_vod_url(tid, mid)
                item = {
                    "topic_id": tid,
                    "topic_name": row["topic_name"] or topic_meta.get("display_name") or (row["streamer"] or ""),
                    "topic_url": build_topic_url(tid) if tid > 0 else vod_url,
                    "message_id": mid,
                    "url": vod_url,
                    "title": row["title"] or "VOD",
                    "streamer": row["streamer"] or topic_meta.get("display_name") or "",
                    "platform": row["platform"] or "",
                    "duration": row["duration"] or "",
                    "size_mb": row["size_mb"],
                    "recorded_at": row["recorded_at"] or "",
                    "finished_at": row["finished_at"] or "",
                    "parts": len(mids) or 1,
                }
                if self._matches_filters(item, platform=platform, date_from=date_from, date_to=date_to):
                    results.append(item)
                    if len(results) >= limit:
                        break
            return results
        except sqlite3.OperationalError as exc:
            logger.warning("FTS5-Suche fehlgeschlagen (Fallback aktiv): %s", exc)
            return None
        finally:
            if conn is not None:
                conn.close()

    def search_vods(
        self,
        query: str = "",
        *,
        platform: str = "",
        date_from: str = "",
        date_to: str = "",
        limit: int = 50,
        auto_refresh: bool = False,
    ) -> dict[str, Any]:
        if auto_refresh:
            self.refresh_if_needed()
        q = (query or "").strip()
        plat = (platform or "").strip().lower()
        d_from = _iso_to_date_str(date_from)
        d_to = _iso_to_date_str(date_to)
        lim = max(1, min(200, int(limit)))

        engine = "memory"
        results: list[dict[str, Any]] | None = None
        if q and self._source == "sqlite" and self._fts_available:
            results = self._query_vods_fts(q, platform=plat, date_from=d_from, date_to=d_to, limit=lim)
            if results is not None:
                engine = "fts5"

        if results is None:
            tokens = [t.lower() for t in re.findall(r"[a-zA-Z0-9äöüÄÖÜß_]+", q)]
            results = []
            for item in self._all_vods:
                if not self._matches_filters(item, platform=plat, date_from=d_from, date_to=d_to):
                    continue
                if tokens:
                    hay = f"{item.get('title', '')} {item.get('streamer', '')} {item.get('topic_name', '')} {item.get('platform', '')}".lower()
                    if not all(tok in hay for tok in tokens):
                        continue
                results.append(item)
                if len(results) >= lim:
                    break

        return {
            "schema_version": SCHEMA_VERSION,
            "source": self._source,
            "engine": engine,
            "fts_available": self._fts_available,
            "query": q,
            "platform": plat,
            "date_from": d_from,
            "date_to": d_to,
            "channel": f"@{CHANNEL_USERNAME}" if CHANNEL_USERNAME else FORUM_CHAT_ID,
            "platforms": self._platforms,
            "total_topics": len(self._topics),
            "indexed_vods": self._total_indexed_vods,
            "count": len(results),
            "results": results,
        }

    def topic_feed(self, topic_id: int, limit: int = 30) -> str | None:
        topic = self._topics.get(int(topic_id))
        items = self._vods_by_topic.get(int(topic_id), [])[:max(1, min(100, int(limit)))]
        if topic is None and not items:
            return None
        name = topic["display_name"] if topic else f"Topic #{topic_id}"
        url = build_topic_url(int(topic_id))
        return build_rss_xml(
            title=f"RippersArchiv · {name}",
            link=url,
            description=f"Neueste archivierte VODs für {name}",
            items=items,
        )

    def recent_feed(self, limit: int = 50) -> str:
        items = self._all_vods[:max(1, min(100, int(limit)))]
        ch_url = f"https://t.me/{CHANNEL_USERNAME}" if CHANNEL_USERNAME else build_topic_url(1)
        return build_rss_xml(
            title="RippersArchiv · Neueste Uploads",
            link=ch_url,
            description="Die neuesten archivierten VODs über alle Topics",
            items=items,
        )

    def search(self, query: str, limit: int = 30, auto_refresh: bool = False) -> dict[str, Any]:
        if auto_refresh:
            self.refresh_if_needed()
        q_raw = (query or "").strip().lower()
        q_norm = normalize_key(q_raw)

        scored: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
        for tid, topic in self._topics.items():
            if not q_raw:
                vods = self._vods_by_topic.get(tid, [])
                # Ohne Suchbegriff: Topics mit dem neuesten VOD ganz oben, dann alphabetisch
                if vods:
                    newest = vods[0]
                    newest_ts = _iso_to_epoch(newest.get("finished_at") or newest.get("recorded_at") or "")
                    newest_mid = int(newest.get("message_id") or 0)
                    score = (0, -newest_ts, -newest_mid, topic["display_name"].lower())
                else:
                    score = (1, 0.0, 0, topic["display_name"].lower())
                scored.append((score, topic))
                continue

            best_rank: int | None = None
            best_len = 9999
            for raw_alias, norm_alias in topic["norm_aliases"]:
                if raw_alias == q_raw or (q_norm and norm_alias == q_norm):
                    rank = 0
                elif raw_alias.startswith(q_raw) or (q_norm and norm_alias.startswith(q_norm)):
                    rank = 1
                elif q_raw in raw_alias or (q_norm and q_norm in norm_alias):
                    rank = 2
                else:
                    continue

                if best_rank is None or rank < best_rank or (rank == best_rank and len(raw_alias) < best_len):
                    best_rank = rank
                    best_len = len(raw_alias)

            if best_rank is not None:
                scored.append(((best_rank, best_len, topic["display_name"].lower()), topic))

        scored.sort(key=lambda item: item[0])
        results = []
        for _, topic in scored[:limit]:
            tid = topic["topic_id"]
            results.append(
                {
                    "topic_id": tid,
                    "display_name": topic["display_name"],
                    "aliases": topic["aliases"],
                    "topic_url": topic["topic_url"],
                    "vods": self._vods_by_topic.get(tid, [])[:MAX_VODS_PER_TOPIC],
                }
            )

        return {
            "schema_version": SCHEMA_VERSION,
            "source": self._source,
            "fts_available": self._fts_available,
            "platforms": self._platforms,
            "query": query.strip(),
            "channel": f"@{CHANNEL_USERNAME}" if CHANNEL_USERNAME else FORUM_CHAT_ID,
            "total_topics": len(self._topics),
            "indexed_vods": self._total_indexed_vods,
            "count": len(results),
            "results": results,
        }


INDEX = SearchIndex()


async def _refresh_loop(app: web.Application) -> None:
    try:
        while True:
            await asyncio.sleep(REFRESH_INTERVAL_SECONDS)
            await asyncio.to_thread(INDEX.refresh_if_needed)
    except asyncio.CancelledError:
        pass


async def _on_startup(app: web.Application) -> None:
    await asyncio.to_thread(INDEX.refresh_if_needed)
    app["refresh_task"] = asyncio.create_task(_refresh_loop(app))


async def _on_cleanup(app: web.Application) -> None:
    task = app.get("refresh_task")
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


async def handle_index(request: web.Request) -> web.Response:
    return web.FileResponse(STATIC_DIR / "index.html")


async def handle_search(request: web.Request) -> web.Response:
    q = request.query.get("q", "")
    try:
        limit = max(1, min(100, int(request.query.get("limit", "30"))))
    except ValueError:
        limit = 30
    data = INDEX.search(q, limit=limit, auto_refresh=False)
    return web.json_response(data)


async def handle_vod_search(request: web.Request) -> web.Response:
    q = request.query.get("q", "")
    platform = request.query.get("platform", "")
    date_from = request.query.get("from", "")
    date_to = request.query.get("to", "")
    try:
        limit = max(1, min(200, int(request.query.get("limit", "50"))))
    except ValueError:
        limit = 50
    data = INDEX.search_vods(q, platform=platform, date_from=date_from, date_to=date_to, limit=limit)
    return web.json_response(data)


async def handle_recent_vods(request: web.Request) -> web.Response:
    platform = request.query.get("platform", "")
    date_from = request.query.get("from", "")
    date_to = request.query.get("to", "")
    try:
        limit = max(1, min(200, int(request.query.get("limit", "50"))))
    except ValueError:
        limit = 50
    data = INDEX.search_vods("", platform=platform, date_from=date_from, date_to=date_to, limit=limit)
    return web.json_response(data)


async def handle_recent_feed(request: web.Request) -> web.Response:
    xml_body = INDEX.recent_feed(limit=50)
    return web.Response(text=xml_body, content_type="application/rss+xml")


async def handle_topic_feed(request: web.Request) -> web.Response:
    raw = request.match_info.get("topic_id", "")
    try:
        topic_id = int(raw)
    except ValueError:
        return web.Response(status=400, text="Invalid topic_id")
    xml_body = INDEX.topic_feed(topic_id, limit=30)
    if xml_body is None:
        return web.Response(status=404, text="Topic not found")
    return web.Response(text=xml_body, content_type="application/rss+xml")


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "schema_version": SCHEMA_VERSION,
            "source": INDEX._source,
            "fts_available": INDEX._fts_available,
            "topics": len(INDEX._topics),
            "indexed_vods": INDEX._total_indexed_vods,
        }
    )


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/search", handle_index)
    app.router.add_get("/search/", handle_index)
    app.router.add_get("/api/search", handle_search)
    app.router.add_get("/search/api/search", handle_search)
    app.router.add_get("/api/vods", handle_vod_search)
    app.router.add_get("/search/api/vods", handle_vod_search)
    app.router.add_get("/api/recent", handle_recent_vods)
    app.router.add_get("/search/api/recent", handle_recent_vods)
    app.router.add_get("/feed/recent.xml", handle_recent_feed)
    app.router.add_get("/search/feed/recent.xml", handle_recent_feed)
    app.router.add_get("/feed/{topic_id}.xml", handle_topic_feed)
    app.router.add_get("/search/feed/{topic_id}.xml", handle_topic_feed)
    app.router.add_get("/health", handle_health)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
