"""Gemeinsamer SQLite-State-Store (DELETE-Journal-Modus) fuer vod_uploader (Phase C).

Buendelt Job-Queue, abgeschlossene Jobs, VOD-Suchindex, RSS-State,
Dashboard-Sessions, Abbruch-Marker und Topic-Cache transaktional in einer
einzigen SQLite-Datenbank. `topic-search` liest dieselbe Datei read-only.
"""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

SCHEMA_VERSION = 1


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class StateDB:
    """Thread-sicherer SQLite-Store mit atomaren Transaktionen."""

    def __init__(self, db_path: str) -> None:
        self.db_path = os.path.abspath(db_path)
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(self.db_path, timeout=10.0, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            # DELETE-Journal-Modus (statt WAL), damit topic-search dieselbe Datei
            # auf einem :ro Docker-Bind-Mount ohne -shm/-wal-Schreibfehler lesen kann.
            self._conn.execute("PRAGMA journal_mode=DELETE;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute("PRAGMA busy_timeout=5000;")
            self._init_schema()

    def _init_schema(self) -> None:
        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS jobs (
                key TEXT PRIMARY KEY,
                job_id TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT 'streamrecorder',
                status TEXT NOT NULL,
                stage TEXT NOT NULL DEFAULT 'queued',
                attempts INTEGER NOT NULL DEFAULT 0,
                error TEXT,
                job_dir TEXT NOT NULL DEFAULT '',
                downloaded INTEGER NOT NULL DEFAULT 0,
                downloaded_size INTEGER NOT NULL DEFAULT 0,
                video_path TEXT,
                payload_json TEXT NOT NULL,
                parts_json TEXT NOT NULL DEFAULT '[]',
                uploaded_message_ids_json TEXT NOT NULL DEFAULT '[]',
                forum_message_ids_json TEXT NOT NULL DEFAULT '[]',
                topic_id INTEGER,
                next_run_at REAL NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_jobs_status_created
                ON jobs (status, created_at);

            CREATE TABLE IF NOT EXISTS done_jobs (
                key TEXT PRIMARY KEY,
                finished_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS vod_index (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                key TEXT,
                job_id TEXT,
                forum_chat_id TEXT,
                topic_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                message_ids_json TEXT NOT NULL DEFAULT '[]',
                streamer TEXT NOT NULL DEFAULT '',
                topic_name TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT 'VOD',
                platform TEXT NOT NULL DEFAULT '',
                duration TEXT NOT NULL DEFAULT '',
                size_mb REAL,
                recorded_at TEXT NOT NULL DEFAULT '',
                finished_at TEXT NOT NULL,
                source TEXT NOT NULL DEFAULT '',
                direct_url TEXT NOT NULL DEFAULT '',
                UNIQUE(topic_id, message_id)
            );

            CREATE INDEX IF NOT EXISTS idx_vod_index_topic_finished
                ON vod_index (topic_id, finished_at DESC);

            CREATE TABLE IF NOT EXISTS rss_meta (
                key TEXT PRIMARY KEY,
                value_json TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS rss_items (
                key TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                updated_at INTEGER NOT NULL,
                first_seen INTEGER NOT NULL,
                next_retry INTEGER NOT NULL DEFAULT 0,
                attempts INTEGER NOT NULL DEFAULT 0,
                channel TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                url TEXT NOT NULL DEFAULT '',
                feed TEXT NOT NULL DEFAULT '',
                published INTEGER,
                thumbnail TEXT,
                media_url TEXT,
                platform TEXT NOT NULL DEFAULT '',
                duration REAL
            );

            CREATE INDEX IF NOT EXISTS idx_rss_items_status_next
                ON rss_items (status, next_retry);

            CREATE TABLE IF NOT EXISTS sessions (
                session_id TEXT PRIMARY KEY,
                user TEXT NOT NULL,
                created_at REAL NOT NULL,
                expires_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS cancelled_jobs (
                key TEXT PRIMARY KEY,
                cancelled_at REAL NOT NULL
            );

            CREATE TABLE IF NOT EXISTS topics (
                chat_id TEXT NOT NULL,
                alias TEXT NOT NULL,
                topic_id INTEGER NOT NULL,
                PRIMARY KEY (chat_id, alias)
            );

            CREATE INDEX IF NOT EXISTS idx_topics_chat_tid
                ON topics (chat_id, topic_id);

            CREATE TABLE IF NOT EXISTS topic_index_messages (
                forum_chat_id TEXT NOT NULL,
                topic_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (forum_chat_id, topic_id)
            );

            CREATE TABLE IF NOT EXISTS topic_meta (
                chat_id TEXT NOT NULL,
                topic_id INTEGER NOT NULL,
                title TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, topic_id)
            );

            CREATE TABLE IF NOT EXISTS topic_redirects (
                chat_id TEXT NOT NULL,
                source_topic_id INTEGER NOT NULL,
                target_topic_id INTEGER NOT NULL,
                mode TEXT NOT NULL DEFAULT 'forward_new',
                merged_at TEXT NOT NULL,
                PRIMARY KEY (chat_id, source_topic_id)
            );

            CREATE INDEX IF NOT EXISTS idx_topic_redirects_chat_target
                ON topic_redirects (chat_id, target_topic_id);

            CREATE TABLE IF NOT EXISTS topic_merge_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                chat_id TEXT NOT NULL,
                source_topic_ids_json TEXT NOT NULL,
                target_topic_id INTEGER NOT NULL DEFAULT 0,
                target_title TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                total_vods INTEGER NOT NULL DEFAULT 0,
                forwarded_vods INTEGER NOT NULL DEFAULT 0,
                total_messages INTEGER NOT NULL DEFAULT 0,
                forwarded_messages INTEGER NOT NULL DEFAULT 0,
                cleanup_status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                completed_at TEXT
            );

            CREATE INDEX IF NOT EXISTS idx_topic_merge_jobs_chat_status
                ON topic_merge_jobs (chat_id, status, id DESC);

            CREATE TABLE IF NOT EXISTS topic_merge_items (
                merge_id INTEGER NOT NULL,
                vod_id INTEGER NOT NULL,
                source_topic_id INTEGER NOT NULL,
                source_message_id INTEGER NOT NULL,
                source_message_ids_json TEXT NOT NULL DEFAULT '[]',
                target_message_id INTEGER,
                target_message_ids_json TEXT,
                sort_key TEXT NOT NULL DEFAULT '',
                status TEXT NOT NULL DEFAULT 'pending',
                error TEXT,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (merge_id, vod_id)
            );

            CREATE INDEX IF NOT EXISTS idx_topic_merge_items_status
                ON topic_merge_items (merge_id, status, sort_key);

            CREATE TABLE IF NOT EXISTS archive_duplicate_pairs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                pair_key TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'open',
                streamer TEXT NOT NULL DEFAULT '',
                cross_source INTEGER NOT NULL DEFAULT 0,
                diff_hours REAL NOT NULL DEFAULT 0,
                diff_sec REAL,
                reason TEXT NOT NULL DEFAULT '',
                a_topic_id INTEGER NOT NULL,
                a_message_id INTEGER NOT NULL,
                b_topic_id INTEGER NOT NULL,
                b_message_id INTEGER NOT NULL,
                payload_json TEXT NOT NULL DEFAULT '{}',
                detected_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_dup_pairs_status_cross
                ON archive_duplicate_pairs (status, cross_source, detected_at DESC);

            CREATE TABLE IF NOT EXISTS kv_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );
            """
        )
        # Migration: source-Spalte in bestehenden vod_index-Tabellen nachziehen
        cols = {
            row["name"]
            for row in self._conn.execute("PRAGMA table_info(vod_index)").fetchall()
        }
        if "source" not in cols:
            self._conn.execute(
                "ALTER TABLE vod_index ADD COLUMN source TEXT NOT NULL DEFAULT ''"
            )
        if "direct_url" not in cols:
            self._conn.execute(
                "ALTER TABLE vod_index ADD COLUMN direct_url TEXT NOT NULL DEFAULT ''"
            )

        # FTS5-Volltextindex fuer topic-search (#13) – optional, falls SQLite FTS5 unterstuetzt
        try:
            self._conn.executescript(
                """
                CREATE VIRTUAL TABLE IF NOT EXISTS vod_index_fts USING fts5(
                    title,
                    streamer,
                    topic_name,
                    platform,
                    content='vod_index',
                    content_rowid='id',
                    tokenize='unicode61 remove_diacritics 2'
                );

                CREATE TRIGGER IF NOT EXISTS vod_index_ai AFTER INSERT ON vod_index BEGIN
                    INSERT INTO vod_index_fts(rowid, title, streamer, topic_name, platform)
                    VALUES (new.id, new.title, new.streamer, new.topic_name, new.platform);
                END;

                CREATE TRIGGER IF NOT EXISTS vod_index_ad AFTER DELETE ON vod_index BEGIN
                    INSERT INTO vod_index_fts(vod_index_fts, rowid, title, streamer, topic_name, platform)
                    VALUES ('delete', old.id, old.title, old.streamer, old.topic_name, old.platform);
                END;

                CREATE TRIGGER IF NOT EXISTS vod_index_au AFTER UPDATE ON vod_index BEGIN
                    INSERT INTO vod_index_fts(vod_index_fts, rowid, title, streamer, topic_name, platform)
                    VALUES ('delete', old.id, old.title, old.streamer, old.topic_name, old.platform);
                    INSERT INTO vod_index_fts(rowid, title, streamer, topic_name, platform)
                    VALUES (new.id, new.title, new.streamer, new.topic_name, new.platform);
                END;
                """
            )
            vod_count = int(self._conn.execute("SELECT COUNT(*) FROM vod_index").fetchone()[0])
            fts_count = int(self._conn.execute("SELECT COUNT(*) FROM vod_index_fts").fetchone()[0])
            if vod_count > 0 and fts_count == 0:
                self._conn.execute("INSERT INTO vod_index_fts(vod_index_fts) VALUES('rebuild')")
        except sqlite3.OperationalError:
            # SQLite ohne FTS5-Erweiterung: topic-search faellt automatisch auf LIKE/Memory zurueck
            pass

        self._conn.execute(
            "INSERT OR REPLACE INTO schema_meta (key, value) VALUES ('schema_version', ?)",
            (str(SCHEMA_VERSION),),
        )
        self._conn.execute(
            "INSERT OR IGNORE INTO schema_meta (key, value) VALUES ('search_rev', '1')"
        )
        # Such-Revisionszaehler: nur relevante Tabellen fuer topic-search erhoehen search_rev,
        # damit Sessions/RSS-Polls keine unnoetigen Full-Reloads in topic-search ausloesen.
        for tbl in ("vod_index", "topics", "topic_meta", "topic_redirects", "jobs"):
            for op in ("INSERT", "UPDATE", "DELETE"):
                self._conn.execute(
                    f"""
                    CREATE TRIGGER IF NOT EXISTS trg_search_rev_{tbl}_{op.lower()}
                    AFTER {op} ON {tbl} BEGIN
                        UPDATE schema_meta
                        SET value = CAST(CAST(value AS INTEGER) + 1 AS TEXT)
                        WHERE key = 'search_rev';
                    END;
                    """
                )
        self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def get_schema_version(self) -> int:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM schema_meta WHERE key = 'schema_version'"
            ).fetchone()
            return int(row["value"]) if row else 0

    # ------------------------------------------------------------------ Jobs

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "key": row["key"],
            "job_id": row["job_id"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "status": row["status"],
            "stage": row["stage"],
            "attempts": int(row["attempts"] or 0),
            "error": row["error"],
            "job_dir": row["job_dir"],
            "downloaded": bool(row["downloaded"]),
            "downloaded_size": int(row["downloaded_size"] or 0),
            "parts": json.loads(row["parts_json"] or "[]"),
            "uploaded_message_ids": json.loads(row["uploaded_message_ids_json"] or "[]"),
            "forum_message_ids": json.loads(row["forum_message_ids_json"] or "[]"),
            "topic_id": row["topic_id"],
            "next_run_at": float(row["next_run_at"] or 0.0),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }
        if row["video_path"]:
            record["video_path"] = row["video_path"]
        return record

    def upsert_job(self, record: Dict[str, Any]) -> None:
        payload = record.get("payload") or {}
        source = str(payload.get("source") or "streamrecorder").strip().lower()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (
                    key, job_id, source, status, stage, attempts, error,
                    job_dir, downloaded, downloaded_size, video_path,
                    payload_json, parts_json, uploaded_message_ids_json,
                    forum_message_ids_json, topic_id, next_run_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    job_id=excluded.job_id,
                    source=excluded.source,
                    status=excluded.status,
                    stage=excluded.stage,
                    attempts=excluded.attempts,
                    error=excluded.error,
                    job_dir=excluded.job_dir,
                    downloaded=excluded.downloaded,
                    downloaded_size=excluded.downloaded_size,
                    video_path=excluded.video_path,
                    payload_json=excluded.payload_json,
                    parts_json=excluded.parts_json,
                    uploaded_message_ids_json=excluded.uploaded_message_ids_json,
                    forum_message_ids_json=excluded.forum_message_ids_json,
                    topic_id=excluded.topic_id,
                    next_run_at=excluded.next_run_at,
                    updated_at=excluded.updated_at
                """,
                (
                    str(record["key"]),
                    str(record.get("job_id") or ""),
                    source,
                    str(record.get("status") or "queued"),
                    str(record.get("stage") or "queued"),
                    int(record.get("attempts") or 0),
                    record.get("error"),
                    str(record.get("job_dir") or ""),
                    1 if record.get("downloaded") else 0,
                    int(record.get("downloaded_size") or 0),
                    record.get("video_path"),
                    json.dumps(payload, ensure_ascii=False),
                    json.dumps(record.get("parts") or [], ensure_ascii=False),
                    json.dumps(record.get("uploaded_message_ids") or [], ensure_ascii=False),
                    json.dumps(record.get("forum_message_ids") or [], ensure_ascii=False),
                    record.get("topic_id"),
                    float(record.get("next_run_at") or 0.0),
                    str(record.get("created_at") or _utcnow()),
                    str(record.get("updated_at") or _utcnow()),
                ),
            )
            self._conn.commit()

    def get_job(self, key: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE key = ?", (key,)).fetchone()
            return self._row_to_job(row) if row else None

    def delete_job(self, key: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM jobs WHERE key = ?", (key,))
            self._conn.commit()
            return cur.rowcount > 0

    def list_jobs(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs").fetchall()
            return {row["key"]: self._row_to_job(row) for row in rows}

    def list_pending_jobs(self) -> List[Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM jobs
                WHERE status IN ('queued', 'running')
                ORDER BY created_at ASC
                """
            ).fetchall()
            return [self._row_to_job(row) for row in rows]

    def claim_next_queued_job(self, now: float | None = None) -> Optional[Dict[str, Any]]:
        """Atomares Claiming des naechsten ausfuehrbaren Jobs aus der Queue."""
        ts = time.time() if now is None else now
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                row = self._conn.execute(
                    """
                    SELECT * FROM jobs
                    WHERE status = 'queued' AND next_run_at <= ?
                    ORDER BY created_at ASC
                    LIMIT 1
                    """,
                    (ts,),
                ).fetchone()
                if row is None:
                    self._conn.commit()
                    return None
                new_attempts = int(row["attempts"] or 0) + 1
                updated_at = _utcnow()
                self._conn.execute(
                    """
                    UPDATE jobs
                    SET status = 'running', attempts = ?, error = NULL, updated_at = ?
                    WHERE key = ?
                    """,
                    (new_attempts, updated_at, row["key"]),
                )
                self._conn.commit()
                claimed = self._row_to_job(row)
                claimed["status"] = "running"
                claimed["attempts"] = new_attempts
                claimed["error"] = None
                claimed["updated_at"] = updated_at
                return claimed
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------- Done jobs

    def mark_done(self, key: str, finished_at: float | None = None) -> None:
        ts = time.time() if finished_at is None else float(finished_at)
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO done_jobs (key, finished_at) VALUES (?, ?)",
                (key, ts),
            )
            self._conn.commit()

    def is_done(self, key: str) -> bool:
        with self._lock:
            row = self._conn.execute(
                "SELECT 1 FROM done_jobs WHERE key = ?", (key,)
            ).fetchone()
            return row is not None

    def list_done(self) -> Dict[str, float]:
        with self._lock:
            rows = self._conn.execute("SELECT key, finished_at FROM done_jobs").fetchall()
            return {row["key"]: float(row["finished_at"]) for row in rows}

    def prune_done(self, cutoff: float) -> int:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM done_jobs WHERE finished_at < ?", (float(cutoff),)
            )
            self._conn.commit()
            return cur.rowcount

    def complete_job_atomic(self, key: str, remember: bool = True, finished_at: float | None = None) -> None:
        """Entfernt Job und traegt ihn transaktional in done_jobs ein."""
        ts = time.time() if finished_at is None else float(finished_at)
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM jobs WHERE key = ?", (key,))
                if remember:
                    self._conn.execute(
                        "INSERT OR REPLACE INTO done_jobs (key, finished_at) VALUES (?, ?)",
                        (key, ts),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ------------------------------------------------------------- VOD index

    def append_vod_index(self, entry: Dict[str, Any]) -> None:
        topic_id = entry.get("topic_id")
        message_id = entry.get("message_id")
        if not message_id:
            mids = entry.get("forum_message_ids") or entry.get("message_ids") or []
            message_id = mids[0] if mids else None
        if not isinstance(topic_id, int) or not isinstance(message_id, int):
            return
        mids = entry.get("message_ids") or entry.get("forum_message_ids") or [message_id]
        size_mb = entry.get("size_mb")
        try:
            size_val = float(size_mb) if size_mb not in (None, "", "N/A") else None
        except (TypeError, ValueError):
            size_val = None
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO vod_index (
                    key, job_id, forum_chat_id, topic_id, message_id,
                    message_ids_json, streamer, topic_name, title,
                    platform, duration, size_mb, recorded_at, finished_at,
                    source, direct_url
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(topic_id, message_id) DO UPDATE SET
                    key=excluded.key,
                    job_id=excluded.job_id,
                    forum_chat_id=excluded.forum_chat_id,
                    message_ids_json=excluded.message_ids_json,
                    streamer=excluded.streamer,
                    topic_name=excluded.topic_name,
                    title=excluded.title,
                    platform=excluded.platform,
                    duration=excluded.duration,
                    size_mb=excluded.size_mb,
                    recorded_at=excluded.recorded_at,
                    finished_at=excluded.finished_at,
                    source=excluded.source,
                    direct_url=excluded.direct_url
                """,
                (
                    entry.get("key"),
                    entry.get("job_id"),
                    str(entry.get("forum_chat_id") or ""),
                    topic_id,
                    message_id,
                    json.dumps(mids, ensure_ascii=False),
                    str(entry.get("streamer") or ""),
                    str(entry.get("topic_name") or ""),
                    str(entry.get("title") or "VOD"),
                    str(entry.get("platform") or ""),
                    str(entry.get("duration") or ""),
                    size_val,
                    str(entry.get("recorded_at") or ""),
                    str(entry.get("finished_at") or _utcnow()),
                    str(entry.get("source") or "").strip().lower(),
                    str(entry.get("direct_url") or "").strip(),
                ),
            )
            self._conn.commit()

    # ------------------------------------------------------------- RSS state

    def load_rss_state(self) -> Dict[str, Any]:
        state: Dict[str, Any] = {"version": 2, "initialized": False, "items": {}, "feeds": {}}
        with self._lock:
            for row in self._conn.execute("SELECT key, value_json FROM rss_meta").fetchall():
                try:
                    state[row["key"]] = json.loads(row["value_json"])
                except json.JSONDecodeError:
                    continue
            items: Dict[str, Dict[str, Any]] = {}
            for row in self._conn.execute("SELECT * FROM rss_items").fetchall():
                entry: Dict[str, Any] = {
                    "t": int(row["updated_at"]),
                    "first": int(row["first_seen"]),
                    "s": row["status"],
                    "ch": row["channel"],
                    "ti": row["title"],
                    "r": row["reason"],
                    "n": int(row["attempts"]),
                }
                if row["url"]:
                    entry["u"] = row["url"]
                if row["feed"]:
                    entry["f"] = row["feed"]
                if row["published"] is not None:
                    entry["p"] = int(row["published"])
                if row["thumbnail"]:
                    entry["th"] = row["thumbnail"]
                if row["media_url"]:
                    entry["m"] = row["media_url"]
                if row["platform"]:
                    entry["pl"] = row["platform"]
                if row["duration"] is not None:
                    entry["d"] = float(row["duration"])
                if row["next_retry"]:
                    entry["next"] = int(row["next_retry"])
                items[row["key"]] = entry
            state["items"] = items
        return state

    def save_rss_state(self, state: Dict[str, Any]) -> None:
        items = state.get("items") or {}
        if len(items) > 20000:
            newest = sorted(items.items(), key=lambda kv: kv[1].get("t", 0), reverse=True)[:20000]
            items = dict(newest)
            state["items"] = items

        meta_rows = [
            ("version", json.dumps(state.get("version", 2))),
            ("initialized", json.dumps(bool(state.get("initialized", False)))),
            ("feeds", json.dumps(state.get("feeds") or {}, ensure_ascii=False)),
        ]
        item_rows = [
            (
                str(key),
                str(entry.get("s") or ""),
                int(entry.get("t") or 0),
                int(entry.get("first") or entry.get("t") or 0),
                int(entry.get("next") or 0),
                int(entry.get("n") or 0),
                str(entry.get("ch") or ""),
                str(entry.get("ti") or ""),
                str(entry.get("r") or ""),
                str(entry.get("u") or ""),
                str(entry.get("f") or ""),
                int(entry["p"]) if entry.get("p") not in (None, "") else None,
                entry.get("th"),
                entry.get("m"),
                str(entry.get("pl") or ""),
                float(entry["d"]) if entry.get("d") not in (None, "") else None,
            )
            for key, entry in items.items()
            if isinstance(entry, dict)
        ]

        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.executemany(
                    "INSERT OR REPLACE INTO rss_meta (key, value_json) VALUES (?, ?)",
                    meta_rows,
                )
                self._conn.execute("DELETE FROM rss_items")
                if item_rows:
                    self._conn.executemany(
                        """
                        INSERT INTO rss_items (
                            key, status, updated_at, first_seen, next_retry, attempts,
                            channel, title, reason, url, feed, published,
                            thumbnail, media_url, platform, duration
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        item_rows,
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # --------------------------------------------------- Sessions & cancels

    def load_sessions(self) -> Dict[str, Dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT session_id, user, created_at, expires_at FROM sessions"
            ).fetchall()
            return {
                row["session_id"]: {
                    "user": row["user"],
                    "created_at": float(row["created_at"]),
                    "expires_at": float(row["expires_at"]),
                }
                for row in rows
            }

    def save_sessions(self, sessions: Dict[str, Dict[str, Any]]) -> None:
        now = time.time()
        rows = [
            (
                str(sid),
                str(info.get("user") or "Admin"),
                float(info.get("created_at") or now),
                float(info.get("expires_at") or now),
            )
            for sid, info in sessions.items()
            if isinstance(info, dict)
        ]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM sessions")
                if rows:
                    self._conn.executemany(
                        "INSERT INTO sessions (session_id, user, created_at, expires_at) VALUES (?, ?, ?, ?)",
                        rows,
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def load_cancelled_jobs(self) -> Dict[str, float]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT key, cancelled_at FROM cancelled_jobs"
            ).fetchall()
            return {row["key"]: float(row["cancelled_at"]) for row in rows}

    def save_cancelled_jobs(self, cancelled: Dict[str, float]) -> None:
        rows = [(str(k), float(ts)) for k, ts in cancelled.items()]
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM cancelled_jobs")
                if rows:
                    self._conn.executemany(
                        "INSERT INTO cancelled_jobs (key, cancelled_at) VALUES (?, ?)",
                        rows,
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    # ---------------------------------------------------------------- Topics

    def load_topics(self) -> Dict[str, Dict[str, int]]:
        result: Dict[str, Dict[str, int]] = {}
        with self._lock:
            rows = self._conn.execute(
                "SELECT chat_id, alias, topic_id FROM topics"
            ).fetchall()
            for row in rows:
                result.setdefault(row["chat_id"], {})[row["alias"]] = int(row["topic_id"])
        return result

    def save_topics(self, cache: Dict[str, Dict[str, int]]) -> None:
        rows = []
        for chat_id, aliases in cache.items():
            if not isinstance(aliases, dict):
                continue
            for alias, tid in aliases.items():
                if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                    rows.append((str(chat_id), str(alias), tid))
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                self._conn.execute("DELETE FROM topics")
                if rows:
                    self._conn.executemany(
                        "INSERT INTO topics (chat_id, alias, topic_id) VALUES (?, ?, ?)",
                        rows,
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def load_topic_titles(self, chat_id: Optional[str] = None) -> Dict[str, Dict[int, str]]:
        result: Dict[str, Dict[int, str]] = {}
        with self._lock:
            if chat_id:
                rows = self._conn.execute(
                    "SELECT chat_id, topic_id, title FROM topic_meta WHERE chat_id = ?",
                    (str(chat_id),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT chat_id, topic_id, title FROM topic_meta"
                ).fetchall()
            for row in rows:
                title = str(row["title"] or "").strip()
                tid = int(row["topic_id"])
                if tid > 0 and title:
                    result.setdefault(str(row["chat_id"]), {})[tid] = title
        return result

    def set_topic_title(self, chat_id: str, topic_id: int, title: str) -> None:
        clean_title = str(title or "").strip()[:128]
        tid = int(topic_id)
        if not clean_title or tid <= 0:
            return
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO topic_meta (chat_id, topic_id, title, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(chat_id, topic_id) DO UPDATE SET
                    title = excluded.title,
                    updated_at = excluded.updated_at
                """,
                (str(chat_id), tid, clean_title, _utcnow()),
            )
            self._conn.commit()

    def delete_topic_title(self, chat_id: str, topic_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM topic_meta WHERE chat_id = ? AND topic_id = ?",
                (str(chat_id), int(topic_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ------------------------------------------------------- Topic redirects

    def load_topic_redirects(self, chat_id: Optional[str] = None) -> Dict[str, Dict[int, int]]:
        result: Dict[str, Dict[int, int]] = {}
        with self._lock:
            if chat_id:
                rows = self._conn.execute(
                    "SELECT chat_id, source_topic_id, target_topic_id FROM topic_redirects WHERE chat_id = ?",
                    (str(chat_id),),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT chat_id, source_topic_id, target_topic_id FROM topic_redirects"
                ).fetchall()
            for row in rows:
                src = int(row["source_topic_id"])
                dst = int(row["target_topic_id"])
                if src > 0 and dst > 0 and src != dst:
                    result.setdefault(str(row["chat_id"]), {})[src] = dst
        return result

    def resolve_topic_redirect(self, chat_id: str, topic_id: int) -> int:
        tid = int(topic_id)
        if tid <= 0:
            return tid
        mapping = self.load_topic_redirects(str(chat_id)).get(str(chat_id), {})
        seen: set[int] = set()
        while tid in mapping and tid not in seen:
            seen.add(tid)
            tid = mapping[tid]
        return tid

    def record_topic_redirects(
        self,
        chat_id: str,
        source_topic_ids: List[int],
        target_topic_id: int,
        mode: str = "forward_new",
    ) -> int:
        """Speichert Redirects source -> target inkl. Pfadkompression fuer Ketten."""
        cid = str(chat_id)
        dst = int(target_topic_id)
        sources = sorted({int(s) for s in source_topic_ids if int(s) > 0 and int(s) != dst})
        if not cid or dst <= 0 or not sources:
            return 0
        now = _utcnow()
        with self._lock:
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                placeholders = ",".join("?" for _ in sources)
                # Bestehende Ketten A -> source direkt auf A -> dst komprimieren
                self._conn.execute(
                    f"""
                    UPDATE topic_redirects
                    SET target_topic_id = ?, merged_at = ?
                    WHERE chat_id = ? AND target_topic_id IN ({placeholders})
                    """,
                    [dst, now, cid, *sources],
                )
                # Falls dst selbst ein Redirect war, entfernen (keine Selbstschleife)
                self._conn.execute(
                    "DELETE FROM topic_redirects WHERE chat_id = ? AND source_topic_id = ?",
                    (cid, dst),
                )
                for src in sources:
                    self._conn.execute(
                        """
                        INSERT INTO topic_redirects (chat_id, source_topic_id, target_topic_id, mode, merged_at)
                        VALUES (?, ?, ?, ?, ?)
                        ON CONFLICT(chat_id, source_topic_id) DO UPDATE SET
                            target_topic_id = excluded.target_topic_id,
                            mode = excluded.mode,
                            merged_at = excluded.merged_at
                        """,
                        (cid, src, dst, str(mode or "forward_new"), now),
                    )
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise
        return len(sources)

    # ------------------------------------------------------- Topic index pins

    def get_topic_index_message_id(self, forum_chat_id: str, topic_id: int) -> Optional[int]:
        with self._lock:
            row = self._conn.execute(
                """
                SELECT message_id FROM topic_index_messages
                WHERE forum_chat_id = ? AND topic_id = ?
                """,
                (str(forum_chat_id), int(topic_id)),
            ).fetchone()
            return int(row["message_id"]) if row else None

    def set_topic_index_message_id(self, forum_chat_id: str, topic_id: int, message_id: int) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO topic_index_messages (forum_chat_id, topic_id, message_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(forum_chat_id, topic_id) DO UPDATE SET
                    message_id = excluded.message_id,
                    updated_at = excluded.updated_at
                """,
                (str(forum_chat_id), int(topic_id), int(message_id), _utcnow()),
            )
            self._conn.commit()

    def delete_topic_index_message_id(self, forum_chat_id: str, topic_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM topic_index_messages WHERE forum_chat_id = ? AND topic_id = ?",
                (str(forum_chat_id), int(topic_id)),
            )
            self._conn.commit()
            return cur.rowcount > 0

    def query_recent_vods(
        self,
        topic_id: int,
        limit: int = 15,
        forum_chat_id: str | None = None,
    ) -> tuple[List[Dict[str, Any]], int]:
        """Liefert die letzten N VODs eines Topics sowie die Gesamtanzahl im Index."""
        chat_filter = str(forum_chat_id or "").strip()
        lim = max(1, int(limit))
        with self._lock:
            total = int(
                self._conn.execute(
                    """
                    SELECT COUNT(*) FROM vod_index
                    WHERE topic_id = ? AND (? = '' OR forum_chat_id = '' OR forum_chat_id = ?)
                    """,
                    (int(topic_id), chat_filter, chat_filter),
                ).fetchone()[0]
            )
            rows = self._conn.execute(
                """
                SELECT * FROM vod_index
                WHERE topic_id = ? AND (? = '' OR forum_chat_id = '' OR forum_chat_id = ?)
                ORDER BY finished_at DESC, id DESC
                LIMIT ?
                """,
                (int(topic_id), chat_filter, chat_filter, lim),
            ).fetchall()
        entries: List[Dict[str, Any]] = []
        for row in rows:
            try:
                mids = json.loads(row["message_ids_json"] or "[]")
            except json.JSONDecodeError:
                mids = []
            entries.append({
                "key": row["key"],
                "job_id": row["job_id"],
                "forum_chat_id": row["forum_chat_id"],
                "topic_id": int(row["topic_id"]),
                "message_id": int(row["message_id"]),
                "message_ids": mids if isinstance(mids, list) else [],
                "streamer": row["streamer"] or "",
                "topic_name": row["topic_name"] or "",
                "title": row["title"] or "VOD",
                "platform": row["platform"] or "",
                "duration": row["duration"] or "",
                "size_mb": row["size_mb"],
                "recorded_at": row["recorded_at"] or "",
                "finished_at": row["finished_at"] or "",
                "source": (row["source"] if "source" in row.keys() else "") or "",
                "direct_url": (row["direct_url"] if "direct_url" in row.keys() else "") or "",
            })
        return entries, total

    def query_all_recent_vods(self, limit: int = 200) -> List[Dict[str, Any]]:
        """Liefert die letzten N VODs ueber alle Topics (z. B. fuer Cross-Source-Dedup)."""
        lim = max(1, int(limit))
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM vod_index
                ORDER BY finished_at DESC, id DESC
                LIMIT ?
                """,
                (lim,),
            ).fetchall()
        entries: List[Dict[str, Any]] = []
        for row in rows:
            try:
                mids = json.loads(row["message_ids_json"] or "[]")
            except json.JSONDecodeError:
                mids = []
            entries.append({
                "key": row["key"],
                "job_id": row["job_id"],
                "forum_chat_id": row["forum_chat_id"],
                "topic_id": int(row["topic_id"]),
                "message_id": int(row["message_id"]),
                "message_ids": mids if isinstance(mids, list) else [],
                "streamer": row["streamer"] or "",
                "topic_name": row["topic_name"] or "",
                "title": row["title"] or "VOD",
                "platform": row["platform"] or "",
                "duration": row["duration"] or "",
                "size_mb": row["size_mb"],
                "recorded_at": row["recorded_at"] or "",
                "finished_at": row["finished_at"] or "",
                "source": (row["source"] if "source" in row.keys() else "") or "",
                "direct_url": (row["direct_url"] if "direct_url" in row.keys() else "") or "",
            })
        return entries

    def query_vod_stats_since(self, since_iso: str) -> Dict[str, Any]:
        """Aggregiert archivierte VODs ab einem ISO-UTC-Zeitstempel fuer den Digest."""
        with self._lock:
            total_all = int(
                self._conn.execute("SELECT COUNT(*) FROM vod_index").fetchone()[0]
            )
            agg = self._conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(size_mb), 0.0) AS total_mb
                FROM vod_index
                WHERE finished_at >= ?
                """,
                (str(since_iso),),
            ).fetchone()
            top_rows = self._conn.execute(
                """
                SELECT
                    COALESCE(NULLIF(topic_name, ''), NULLIF(streamer, ''), 'Unbekannt') AS label,
                    COUNT(*) AS cnt,
                    COALESCE(SUM(size_mb), 0.0) AS total_mb
                FROM vod_index
                WHERE finished_at >= ?
                GROUP BY label
                ORDER BY cnt DESC, total_mb DESC
                LIMIT 5
                """,
                (str(since_iso),),
            ).fetchall()
        return {
            "count": int(agg["cnt"] or 0),
            "total_size_mb": float(agg["total_mb"] or 0.0),
            "total_all": total_all,
            "top_topics": [
                {
                    "label": row["label"],
                    "count": int(row["cnt"] or 0),
                    "size_mb": float(row["total_mb"] or 0.0),
                }
                for row in top_rows
            ],
        }

    # ---------------------------------------------------------------- KV meta

    def get_meta(self, key: str) -> Optional[str]:
        with self._lock:
            row = self._conn.execute(
                "SELECT value FROM kv_meta WHERE key = ?", (str(key),)
            ).fetchone()
            return str(row["value"]) if row else None

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO kv_meta (key, value) VALUES (?, ?)",
                (str(key), str(value)),
            )
            self._conn.commit()

    def stats(self) -> Dict[str, int]:
        with self._lock:
            return {
                "schema_version": self.get_schema_version(),
                "jobs": self._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0],
                "done_jobs": self._conn.execute("SELECT COUNT(*) FROM done_jobs").fetchone()[0],
                "vod_index": self._conn.execute("SELECT COUNT(*) FROM vod_index").fetchone()[0],
                "rss_items": self._conn.execute("SELECT COUNT(*) FROM rss_items").fetchone()[0],
                "sessions": self._conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0],
                "cancelled_jobs": self._conn.execute("SELECT COUNT(*) FROM cancelled_jobs").fetchone()[0],
                "topics": self._conn.execute("SELECT COUNT(*) FROM topics").fetchone()[0],
            }
