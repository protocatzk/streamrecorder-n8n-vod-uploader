import asyncio
import json
import logging
import os
import re
import sqlite3
from datetime import datetime
from pathlib import Path
from typing import Any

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


class SearchIndex:
    def __init__(self) -> None:
        self._topics_mtime: float | None = None
        self._index_mtime: float | None = None
        self._jobs_mtime: float | None = None
        self._db_sig: tuple[float, float] | None = None
        self._topics: dict[int, dict[str, Any]] = {}
        self._vods_by_topic: dict[int, list[dict[str, Any]]] = {}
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

            def add_entry(topic_id: int, message_id: int, item: dict[str, Any]) -> None:
                if topic_id <= 0 or message_id <= 0:
                    return
                by_topic.setdefault(topic_id, {})[message_id] = item

            for row in conn.execute("SELECT * FROM vod_index").fetchall():
                tid = int(row["topic_id"])
                mid = int(row["message_id"])
                try:
                    mids = json.loads(row["message_ids_json"] or "[]")
                except json.JSONDecodeError:
                    mids = []
                add_entry(
                    tid,
                    mid,
                    {
                        "message_id": mid,
                        "url": build_vod_url(tid, mid),
                        "title": row["title"] or "VOD",
                        "streamer": row["streamer"] or "",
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
                    add_entry(
                        tid,
                        mid,
                        {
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

            sorted_by_topic: dict[int, list[dict[str, Any]]] = {}
            total = 0
            for tid, items_map in by_topic.items():
                items = sorted(
                    items_map.values(),
                    key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                    reverse=True,
                )
                sorted_by_topic[tid] = items
                total += len(items)

            # Atomarer Swap der fertigen Snapshots im Speicher.
            self._topics = topics
            self._vods_by_topic = sorted_by_topic
            self._total_indexed_vods = total
            logger.info("SQLite-Index aktualisiert: %d Topics, %d VODs.", len(topics), total)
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
        total = 0
        for tid, items_map in by_topic.items():
            items = sorted(
                items_map.values(),
                key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                reverse=True,
            )
            sorted_by_topic[tid] = items
            total += len(items)

        self._vods_by_topic = sorted_by_topic
        self._total_indexed_vods = total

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


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "schema_version": SCHEMA_VERSION,
            "source": INDEX._source,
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
    app.router.add_get("/health", handle_health)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
