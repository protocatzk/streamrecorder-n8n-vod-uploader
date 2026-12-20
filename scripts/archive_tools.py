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


def normalize_key(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "", str(text or "")).lower()


def _iso_to_epoch(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _parse_duration_sec(raw: Any) -> float:
    text = str(raw or "").strip().lower()
    if not text or text == "n/a":
        return 0.0
    if text.isdigit():
        return float(text)
    if ":" in text:
        try:
            nums = [float(p) for p in text.split(":")]
        except ValueError:
            return 0.0
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
    return 0.0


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


def _pick_display_name(aliases: list[str]) -> str:
    handles = [a for a in aliases if a.startswith("@")]
    if handles:
        return handles[0]
    return sorted(aliases, key=lambda x: (len(x), x.lower()))[0]


def _build_topic_display_lookup(db: StateDB, chat_id: str) -> tuple[dict[int, str], list[tuple[int, str, str]]]:
    topics = db.load_topics().get(chat_id, {})
    titles = db.load_topic_titles(chat_id).get(chat_id, {})
    grouped: dict[int, list[str]] = {}
    candidates: list[tuple[int, str, str]] = []
    for alias, tid in topics.items():
        if tid > 0:
            grouped.setdefault(tid, []).append(alias)
    tid_to_name: dict[int, str] = {}
    for tid, aliases in grouped.items():
        disp = titles.get(tid) or _pick_display_name(aliases)
        tid_to_name[tid] = disp
        for a in aliases:
            candidates.append((tid, disp, normalize_key(a)))
    for tid, title in titles.items():
        if tid not in tid_to_name:
            tid_to_name[tid] = title
            candidates.append((tid, title, normalize_key(title)))
    return tid_to_name, candidates


def _suggest_topic(name: str, candidates: list[tuple[int, str, str]]) -> dict[str, Any] | None:
    norm = normalize_key(name)
    if not norm:
        return None
    best: tuple[tuple[int, int], dict[str, Any]] | None = None
    for tid, disp, c_norm in candidates:
        if not c_norm:
            continue
        if c_norm == norm:
            rank = (0, len(c_norm))
        elif len(norm) >= 4 and len(c_norm) >= 4 and (c_norm.startswith(norm) or norm.startswith(c_norm)):
            rank = (1, abs(len(c_norm) - len(norm)))
        elif len(norm) >= 4 and len(c_norm) >= 4 and (c_norm in norm or norm in c_norm):
            rank = (2, abs(len(c_norm) - len(norm)))
        else:
            continue
        if best is None or rank < best[0]:
            best = (rank, {"topic_id": tid, "display_name": disp})
    return best[1] if best else None


def cmd_unmapped(db: StateDB, *, chat_id: str, limit: int) -> dict[str, Any]:
    cid = _default_chat_id(db, chat_id)
    _, candidates = _build_topic_display_lookup(db, cid)
    with db._lock:
        rows = db._conn.execute(
            "SELECT streamer, topic_name, size_mb, recorded_at, finished_at FROM vod_index WHERE topic_id = 0"
        ).fetchall()
    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        raw_name = str(row["streamer"] or row["topic_name"] or "").strip()
        norm = normalize_key(raw_name) or "(unbekannt)"
        b = buckets.setdefault(norm, {"name": raw_name or "(unbekannt)", "count": 0, "size_mb": 0.0})
        b["count"] += 1
        b["size_mb"] += float(row["size_mb"] or 0.0)
    top = sorted(buckets.values(), key=lambda x: (-x["count"], x["name"].lower()))[:limit]
    results = []
    for b in top:
        results.append({
            "name": b["name"],
            "count": b["count"],
            "size_mb": round(b["size_mb"], 1),
            "suggested_topic": _suggest_topic(b["name"], candidates),
        })
    return {
        "total_unmapped_vods": len(rows),
        "unique_streamers": len(buckets),
        "results": results,
    }


def cmd_map_alias(
    db: StateDB,
    *,
    chat_id: str,
    alias: str,
    topic_id: int,
    dry_run: bool = False,
) -> dict[str, Any]:
    cid = _default_chat_id(db, chat_id)
    if not cid:
        raise ValueError("Kein chat_id gefunden (bitte --chat-id angeben).")
    clean_alias = str(alias or "").strip()
    tid = int(topic_id)
    norm_target = normalize_key(clean_alias)
    if not clean_alias or not norm_target or tid <= 0:
        raise ValueError("Ungueltiger Alias oder topic_id.")

    tid_to_name, _ = _build_topic_display_lookup(db, cid)
    topic_label = tid_to_name.get(tid) or clean_alias

    with db._lock:
        rows = db._conn.execute(
            "SELECT id, message_id, streamer, topic_name FROM vod_index WHERE topic_id = 0"
        ).fetchall()
        matched_rows = [
            row for row in rows
            if normalize_key(row["streamer"] or row["topic_name"] or "") == norm_target
        ]
        updated = 0
        skipped_conflict = 0
        if not dry_run:
            db._conn.execute(
                "INSERT OR REPLACE INTO topics (chat_id, alias, topic_id) VALUES (?, ?, ?)",
                (cid, clean_alias, tid),
            )
            for row in matched_rows:
                try:
                    db._conn.execute(
                        "UPDATE vod_index SET topic_id = ?, topic_name = ? WHERE id = ?",
                        (tid, topic_label, int(row["id"])),
                    )
                    updated += 1
                except sqlite3.IntegrityError:
                    skipped_conflict += 1
            db._conn.commit()
            try:
                db._conn.execute("INSERT INTO vod_index_fts(vod_index_fts) VALUES('rebuild')")
                db._conn.commit()
            except Exception:
                pass
        else:
            updated = len(matched_rows)

    return {
        "chat_id": cid,
        "alias": clean_alias,
        "topic_id": tid,
        "topic_label": topic_label,
        "matched_vods": len(matched_rows),
        "updated_vods": updated,
        "skipped_conflicts": skipped_conflict,
        "dry_run": dry_run,
    }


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
    dur_tol: float = 180.0,
    limit: int = 50,
) -> dict[str, Any]:
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT topic_id, message_id, streamer, topic_name, title, platform,
                   source, duration, size_mb, recorded_at, finished_at, direct_url
            FROM vod_index
            """
        ).fetchall()
    by_streamer: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        s_norm = normalize_key(item.get("streamer") or item.get("topic_name") or "")
        if len(s_norm) < 2:
            continue
        item["_ts"] = _iso_to_epoch(item.get("recorded_at") or item.get("finished_at") or "")
        item["_dur"] = _parse_duration_sec(item.get("duration"))
        item["_sz"] = float(item.get("size_mb") or 0.0)
        if item["_ts"] > 0:
            by_streamer.setdefault(s_norm, []).append(item)

    window_sec = max(3600.0, float(window_hours) * 3600.0)
    pairs: list[dict[str, Any]] = []
    for s_norm, items in by_streamer.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: x["_ts"])
        for i in range(len(items)):
            a = items[i]
            for j in range(i + 1, len(items)):
                b = items[j]
                if b["_ts"] - a["_ts"] > window_sec:
                    break
                dur_ok = a["_dur"] > 0 and b["_dur"] > 0 and abs(a["_dur"] - b["_dur"]) <= dur_tol
                sz_ok = a["_sz"] > 0 and b["_sz"] > 0 and (abs(a["_sz"] - b["_sz"]) / max(a["_sz"], b["_sz"])) <= 0.15
                same_title = bool(
                    normalize_key(a.get("title") or "")
                    and normalize_key(a.get("title") or "") == normalize_key(b.get("title") or "")
                )
                if not (dur_ok or (same_title and (sz_ok or abs(b["_ts"] - a["_ts"]) <= 7200))):
                    continue
                pairs.append({
                    "streamer": a.get("streamer") or b.get("streamer") or s_norm,
                    "cross_source": (a.get("source") or "") != (b.get("source") or ""),
                    "diff_hours": round(abs(b["_ts"] - a["_ts"]) / 3600.0, 1),
                    "a": {
                        "topic_id": a["topic_id"],
                        "message_id": a["message_id"],
                        "source": a.get("source") or "",
                        "title": a.get("title") or "",
                        "duration": a.get("duration") or "",
                    },
                    "b": {
                        "topic_id": b["topic_id"],
                        "message_id": b["message_id"],
                        "source": b.get("source") or "",
                        "title": b.get("title") or "",
                        "duration": b.get("duration") or "",
                    },
                })
    pairs.sort(key=lambda p: 0 if p["cross_source"] else 1)
    return {
        "total_pairs": len(pairs),
        "cross_source_pairs": sum(1 for p in pairs if p["cross_source"]),
        "results": pairs[:limit],
    }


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
