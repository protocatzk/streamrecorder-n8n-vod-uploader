#!/usr/bin/env python3
"""Archiv-Pflege-CLI (stdlib-only + state_db.py).

Subcommands:
  unmapped    Zeigt die haeufigsten Streamer ohne Topic-Zuordnung inkl. Vorschlaegen.
  map-alias   Ordnet einen Alias einem Forum-Topic zu und aktualisiert vod_index (topic_id=0).
  set-title   Setzt den echten Telegram-Topic-Titel in topic_meta.
  sync-titles Importiert topic_created-Titel aus einem Forum-Export (result.json).
  duplicates  Listet potenzielle Doppel-Uploads im Archiv auf.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

from state_db import StateDB  # noqa: E402
import archive_maintenance as am  # noqa: E402


def _default_chat_id(db: StateDB, chat_id: str = "") -> str:
    if chat_id.strip():
        return chat_id.strip()
    env_cid = os.getenv("TELEGRAM_FORUM_CHAT_ID", "").strip()
    if env_cid:
        return env_cid
    topics = db.load_topics()
    if topics:
        return next(iter(topics.keys()))
    titles = db.load_topic_titles()
    if titles:
        return next(iter(titles.keys()))
    return ""


def cmd_unmapped(db: StateDB, *, chat_id: str, limit: int) -> dict[str, Any]:
    cid = _default_chat_id(db, chat_id)
    return am.list_unmapped_streamers(db, cid, limit=limit)


def cmd_map_alias(
    db: StateDB,
    *,
    chat_id: str,
    alias: str,
    topic_id: int,
    dry_run: bool = False,
) -> dict[str, Any]:
    cid = _default_chat_id(db, chat_id)
    return am.map_unmapped_alias(db, cid, alias, topic_id, dry_run=dry_run)


def cmd_set_title(db: StateDB, *, chat_id: str, topic_id: int, title: str) -> dict[str, Any]:
    cid = _default_chat_id(db, chat_id)
    if not cid:
        raise ValueError("Kein chat_id gefunden (bitte --chat-id angeben).")
    clean_title = str(title or "").strip()[:128]
    tid = int(topic_id)
    if not clean_title or tid <= 0:
        raise ValueError("Titel und positive topic_id erforderlich.")
    db.set_topic_title(cid, tid, clean_title)
    return {"chat_id": cid, "topic_id": tid, "title": clean_title}


def cmd_sync_titles(db: StateDB, *, export_file: Path, chat_id: str = "") -> dict[str, Any]:
    data = json.loads(export_file.read_text(encoding="utf-8"))
    raw_id = str(data.get("id") or "").strip()
    cid = chat_id.strip() or (f"-100{raw_id}" if raw_id and not raw_id.startswith("-100") else _default_chat_id(db, ""))
    if not cid:
        raise ValueError("Konnte chat_id nicht bestimmen (bitte --chat-id angeben).")
    count = 0
    for msg in data.get("messages") or []:
        if msg.get("type") == "service" and msg.get("action") == "topic_created":
            tid = int(msg.get("id") or 0)
            title = str(msg.get("title") or "").strip()
            if tid > 0 and title:
                db.set_topic_title(cid, tid, title)
                count += 1
    return {"chat_id": cid, "titles_synced": count}


def cmd_duplicates(
    db: StateDB,
    *,
    window_hours: float = 24.0,
    dur_tol: float = 120.0,
    limit: int = 50,
    cross_source_only: bool = True,
) -> dict[str, Any]:
    summary = am.scan_duplicates(
        db,
        cross_source_only=cross_source_only,
        window_hours=window_hours,
        duration_tolerance_sec=dur_tol,
    )
    listed = am.list_duplicates(
        db,
        scope="cross" if cross_source_only else "all",
        status="open",
        offset=0,
        limit=limit,
    )
    return {"scan": summary, "total_pairs": listed["total"], "results": listed["results"]}


def main() -> int:
    parser = argparse.ArgumentParser(description="Archiv-Pflege-Tool fuer state.db")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.getenv("STATE_DB_FILE") or "vod-uploader/state_data/state.db"),
        help="Pfad zu state.db",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_un = sub.add_parser("unmapped", help="Haeufigste ungemappte Streamer anzeigen")
    p_un.add_argument("--chat-id", default="")
    p_un.add_argument("--limit", type=int, default=50)

    p_map = sub.add_parser("map-alias", help="Alias einem Topic zuordnen und vod_index nachziehen")
    p_map.add_argument("--chat-id", default="")
    p_map.add_argument("--alias", required=True)
    p_map.add_argument("--topic-id", type=int, required=True)
    p_map.add_argument("--dry-run", action="store_true")

    p_title = sub.add_parser("set-title", help="Echten Telegram-Topic-Titel speichern")
    p_title.add_argument("--chat-id", default="")
    p_title.add_argument("--topic-id", type=int, required=True)
    p_title.add_argument("--title", required=True)

    p_sync = sub.add_parser("sync-titles", help="topic_created-Titel aus Forum-Export importieren")
    p_sync.add_argument("export_file", type=Path)
    p_sync.add_argument("--chat-id", default="")

    p_dup = sub.add_parser("duplicates", help="Potenzielle Doppel-Uploads melden")
    p_dup.add_argument("--window-hours", type=float, default=24.0)
    p_dup.add_argument("--dur-tol", type=float, default=180.0)
    p_dup.add_argument("--limit", type=int, default=50)

    args = parser.parse_args()
    if not args.db.exists():
        print(f"FEHLER: state.db nicht gefunden: {args.db}", file=sys.stderr)
        return 1

    db = StateDB(str(args.db))
    try:
        if args.command == "unmapped":
            out = cmd_unmapped(db, chat_id=args.chat_id, limit=args.limit)
        elif args.command == "map-alias":
            out = cmd_map_alias(
                db,
                chat_id=args.chat_id,
                alias=args.alias,
                topic_id=args.topic_id,
                dry_run=args.dry_run,
            )
        elif args.command == "set-title":
            out = cmd_set_title(db, chat_id=args.chat_id, topic_id=args.topic_id, title=args.title)
        elif args.command == "sync-titles":
            out = cmd_sync_titles(db, export_file=args.export_file, chat_id=args.chat_id)
        else:
            out = cmd_duplicates(
                db,
                window_hours=args.window_hours,
                dur_tol=args.dur_tol,
                limit=args.limit,
            )
    finally:
        db.close()

    print(json.dumps(out, indent=2, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
