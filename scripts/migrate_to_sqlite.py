#!/usr/bin/env python3
"""Idempotentes Migrationsskript: JSON/JSONL-Dateien -> SQLite (state.db).

Sicher mehrfach ausfuehrbar: bestehende Eintraege in der Datenbank bleiben
erhalten bzw. werden ohne Duplikate aktualisiert. Die Quelldateien werden
niemals geloescht.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

from state_db import StateDB  # noqa: E402


def _read_json(path: Path, default: Any) -> Any:
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as fh:
        raw = fh.read().strip()
        return json.loads(raw) if raw else default


def migrate(
    state_dir: Path,
    db_path: Path,
    rss_state_file: Path,
    topics_cache_file: Path,
    dry_run: bool = False,
) -> dict[str, int]:
    jobs_file = state_dir / "jobs.json"
    done_file = state_dir / "done.json"
    vod_index_file = state_dir / "vod_index.jsonl"
    sessions_file = state_dir / "sessions.json"
    cancelled_file = state_dir / "cancelled_jobs.json"

    jobs_raw = _read_json(jobs_file, {})
    jobs = jobs_raw.get("jobs", jobs_raw) if isinstance(jobs_raw, dict) else {}
    done = _read_json(done_file, {})
    sessions = _read_json(sessions_file, {})
    cancelled = _read_json(cancelled_file, {})
    rss_state = _read_json(rss_state_file, None)
    topics_cache = _read_json(topics_cache_file, None)

    vod_rows: list[dict[str, Any]] = []
    if vod_index_file.exists():
        with vod_index_file.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                    if isinstance(row, dict):
                        vod_rows.append(row)
                except json.JSONDecodeError:
                    continue

    counts = {
        "jobs": len(jobs) if isinstance(jobs, dict) else 0,
        "done_jobs": len(done) if isinstance(done, dict) else 0,
        "vod_index": len(vod_rows),
        "rss_items": len((rss_state or {}).get("items", {})) if isinstance(rss_state, dict) else 0,
        "sessions": len(sessions) if isinstance(sessions, dict) else 0,
        "cancelled_jobs": len(cancelled) if isinstance(cancelled, dict) else 0,
        "topics": sum(len(v) for v in (topics_cache or {}).values() if isinstance(v, dict)) if isinstance(topics_cache, dict) else 0,
    }

    if dry_run:
        print(f"[dry-run] Ziel-DB: {db_path}")
        print(f"[dry-run] Zu importierende Eintraege: {json.dumps(counts)}")
        return counts

    db = StateDB(str(db_path))
    try:
        # 1. Jobs (idempotent: nur fehlende einfuegen, um laufenden DB-Stand nicht zu ueberschreiben)
        if isinstance(jobs, dict):
            existing_jobs = db.list_jobs()
            for key, record in jobs.items():
                if not isinstance(record, dict):
                    continue
                rec = dict(record)
                rec.setdefault("key", str(key))
                if rec["key"] not in existing_jobs:
                    db.upsert_job(rec)

        # 2. Abgeschlossene Jobs
        if isinstance(done, dict):
            existing_done = db.list_done()
            for key, ts in done.items():
                if str(key) in existing_done:
                    continue
                try:
                    db.mark_done(str(key), float(ts))
                except (TypeError, ValueError):
                    continue

        # 3. VOD-Index (UNIQUE(topic_id, message_id) macht INSERT OR UPDATE idempotent)
        for row in vod_rows:
            db.append_vod_index(row)

        # 4. RSS-State (Merge: DB-Stand gewinnt bei Konflikt, damit Retries nicht zurueckgesetzt werden)
        if isinstance(rss_state, dict):
            current_rss = db.load_rss_state()
            merged_items = dict(rss_state.get("items") or {})
            merged_items.update(current_rss.get("items") or {})
            merged_feeds = dict(rss_state.get("feeds") or {})
            merged_feeds.update(current_rss.get("feeds") or {})
            merged = {
                "version": max(int(current_rss.get("version") or 2), int(rss_state.get("version") or 2)),
                "initialized": bool(current_rss.get("initialized") or rss_state.get("initialized")),
                "feeds": merged_feeds,
                "items": merged_items,
            }
            db.save_rss_state(merged)

        # 5. Sessions (abgelaufene direkt ausfiltern, Merge mit DB-Stand)
        now = time.time()
        if isinstance(sessions, dict):
            merged_sessions = db.load_sessions()
            for sid, info in sessions.items():
                if not isinstance(info, dict):
                    continue
                try:
                    exp = float(info.get("expires_at") or 0)
                except (TypeError, ValueError):
                    continue
                if exp > now and str(sid) not in merged_sessions:
                    merged_sessions[str(sid)] = info
            db.save_sessions(merged_sessions)

        # 6. Cancelled-Marker (Merge)
        if isinstance(cancelled, dict):
            merged_cancelled = db.load_cancelled_jobs()
            for key, ts in cancelled.items():
                try:
                    if str(key) not in merged_cancelled:
                        merged_cancelled[str(key)] = float(ts)
                except (TypeError, ValueError):
                    continue
            db.save_cancelled_jobs(merged_cancelled)

        # 7. Topics (Merge)
        if isinstance(topics_cache, dict):
            merged_topics = db.load_topics()
            for chat_id, aliases in topics_cache.items():
                if not isinstance(aliases, dict):
                    continue
                bucket = merged_topics.setdefault(str(chat_id), {})
                for alias, tid in aliases.items():
                    if str(alias) not in bucket and isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                        bucket[str(alias)] = tid
            db.save_topics(merged_topics)

        # Restriktive Dateirechte fuer DB (enthaelt Sessions)
        for suffix in ("", "-wal", "-shm"):
            p = f"{db_path}{suffix}"
            if os.path.exists(p):
                try:
                    os.chmod(p, 0o600)
                except OSError:
                    pass

        stats = db.stats()
        print(f"[OK] SQLite-Migration abgeschlossen: {db_path}")
        print(f"[OK] DB-Bestand: {json.dumps(stats)}")
        return stats
    finally:
        db.close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Idempotente Migration von JSON/JSONL nach SQLite (state.db)")
    parser.add_argument("--state-dir", default=str(REPO_ROOT / "vod-uploader" / "state_data"))
    parser.add_argument("--db-path", default=None, help="Standard: <state-dir>/state.db")
    parser.add_argument("--rss-state", default=str(REPO_ROOT / "vod-uploader" / "rss_data" / "rss_state.json"))
    parser.add_argument("--topics-cache", default=str(REPO_ROOT / "vod-uploader" / "topics_data" / "topics_cache.json"))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    state_dir = Path(args.state_dir)
    db_path = Path(args.db_path) if args.db_path else (state_dir / "state.db")
    migrate(
        state_dir=state_dir,
        db_path=db_path,
        rss_state_file=Path(args.rss_state),
        topics_cache_file=Path(args.topics_cache),
        dry_run=args.dry_run,
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
