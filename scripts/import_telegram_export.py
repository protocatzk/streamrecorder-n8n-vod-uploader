#!/usr/bin/env python3
"""Offline-Importer: Liest einen Telegram-Desktop JSON-Export (`result.json`)
ein und fuellt `vod_index` (inkl. SQLite FTS5) in `state.db`.

Unterstuetzt sowohl:
  1. Channel-Exporte (z. B. `Rippers Streamrecordings`, type=public_channel):
     - Parst `Neues Stream-Recording`, `Neues RSS-Video` und aeltere Uploads
       (z. B. `tiktok_@handle_YYYY-MM-DD HH-MM-SS_720p_Title.mp4`).
     - Mappt Streamer ueber die `topics`-Tabelle in `state.db` auf ihre Forum-Topic-ID.
     - Speichert den direkten Telegram-Channel-Link in `direct_url`
       (`https://t.me/c/<channel_id>/<msg_id>` oder `--channel-username`).
     - Ueberspringt Eintraege, deren `(source, recording_id)` bereits nativ aus
       dem Forum indexiert ist.
  2. Forum-Supergruppen-Exporte (type=public_supergroup / private_supergroup):
     - Liest `topic_id` direkt aus `reply_to_message_id` / `topic_created`.
     - Laesst `direct_url` leer, sodass `topic-search` native Forum-Links erzeugt.

Beispiele:
  python3 scripts/import_telegram_export.py result.json --db vod-uploader/state_data/state.db --dry-run
  python3 scripts/import_telegram_export.py result.json --db vod-uploader/state_data/state.db --rebuild-fts
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "vod-uploader"))

from state_db import StateDB  # noqa: E402


def format_duration_seconds(seconds: Any) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "N/A"
    if total <= 0:
        return "N/A"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    return f"{hours}:{minutes:02d}:{secs:02d}" if hours else f"{minutes}:{secs:02d}"

_PART_PAREN_RE = re.compile(r"\(\s*Teil\s+(\d+)\s*/\s*(\d+)\s*\)", re.IGNORECASE)
_PART_TRAIL_RE = re.compile(r"\bTeil\s+(\d+)(?:\s*/\s*(\d+))?\s*$", re.IGNORECASE)
_FIELD_STREAMER_RE = re.compile(r"(?:Streamer|Kanal)\s*:\s*(.+)")
_FIELD_TITLE_RE = re.compile(r"Titel\s*:\s*(.+)")
_FIELD_CATEGORY_RE = re.compile(r"Kategorie\s*:\s*(.+)")
_FIELD_PLATFORM_RE = re.compile(r"Plattform\s*:\s*(.+)")
_FIELD_DATE_RE = re.compile(r"Datum\s*:\s*(.+)")
_FIELD_DURATION_RE = re.compile(r"(?:Gesamt)?[Dd]auer\s*:\s*(.+)")
_FIELD_SIZE_RE = re.compile(
    r"(?:Gesamt)?[Gg]r(?:ö|oe)ße\s*:\s*([0-9]+(?:[.,][0-9]+)?)\s*(TB|GB|GiB|MB|MiB|KB)",
    re.IGNORECASE,
)
_FIELD_ID_RE = re.compile(r"🆔\s*(?:ID\s*:\s*)?([^\s]+)|^\s*ID\s*:\s*([^\s]+)", re.MULTILINE)

# Aeltere Dateinamen/Captions wie:
# tiktok_@adisab333_2026-10-09 21-12-08_720p_AdisaB
# twitch_gutmenschenpartei_2026-10-06 11-55-24_720p_Just Chatting_Title
_LEGACY_STREAMREC_RE = re.compile(
    r"^(tiktok|twitch|kick)_(@?[A-Za-z0-9._-]+?)_(\d{4}-\d{2}-\d{2})[ _](\d{2}-\d{2}-\d{2})"
    r"(?:_(\d{3,4}p))?(?:_(.+))?$",
    re.IGNORECASE,
)
_LEGACY_SHORT_RE = re.compile(
    r"^(@?[A-Za-z0-9._-]+)\s+(tiktok|twitch|kick|youtube)\s+(\d{2}\.\d{2}\.\d{2,4})(?:\s+(.+))?$",
    re.IGNORECASE,
)

_SKIP_PREFIXES = (
    "📑 VOD-Übersicht",
    "VOD-Übersicht",
    "📊 Tages-Digest",
    "📊 Wochen-Digest",
)

_PLATFORM_KEYWORDS = (
    ("tiktok", "tiktok"),
    ("twitch", "twitch"),
    ("kick", "kick"),
    ("youtube", "youtube"),
    ("youtu.be", "youtube"),
    ("twitter", "x"),
    ("x (", "x"),
    ("instagram", "instagram"),
    ("facebook", "facebook"),
    ("vimeo", "vimeo"),
    ("reddit", "reddit"),
    ("streamable", "streamable"),
    ("odysee", "odysee"),
    ("rumble", "rumble"),
    ("bitchute", "bitchute"),
    ("dailymotion", "dailymotion"),
    ("bilibili", "bilibili"),
    ("vk", "vk"),
)


def normalize_key(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "", str(text or "")).lower()


def flatten_text(raw: Any) -> str:
    if isinstance(raw, str):
        return raw
    if isinstance(raw, list):
        parts: list[str] = []
        for item in raw:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                parts.append(str(item.get("text") or ""))
        return "".join(parts)
    return str(raw or "")


def _parse_platform(raw: str) -> str:
    low = str(raw or "").strip().lower()
    if not low:
        return ""
    for needle, canonical in _PLATFORM_KEYWORDS:
        if needle in low:
            return canonical
    cleaned = re.sub(r"[^a-z0-9]+", " ", low).strip()
    return cleaned.split()[0] if cleaned else ""


def _parse_date_to_iso(raw: str) -> str:
    text = str(raw or "").strip().replace("Uhr", "").strip()
    if not text:
        return ""
    for fmt in (
        "%d.%m.%Y, %H:%M",
        "%d.%m.%Y %H:%M",
        "%d.%m.%Y, %H:%M:%S",
        "%d.%m.%Y %H:%M:%S",
        "%d.%m.%Y",
        "%d.%m.%y",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%Y-%m-%d %H-%M-%S",
        "%Y-%m-%dT%H:%M",
        "%Y-%m-%d",
    ):
        try:
            dt = datetime.strptime(text, fmt).replace(tzinfo=timezone.utc)
            return dt.isoformat(timespec="seconds")
        except ValueError:
            continue
    return ""


def _parse_size_mb(raw_num: str, unit: str) -> float | None:
    try:
        val = float(str(raw_num).replace(",", "."))
    except ValueError:
        return None
    u = unit.lower()
    if u == "tb":
        return round(val * 1024 * 1024, 1)
    if u in ("gb", "gib"):
        return round(val * 1024, 1)
    if u == "kb":
        return round(val / 1024, 1)
    return round(val, 1)


def parse_export_video(msg: dict[str, Any]) -> dict[str, Any] | None:
    """Parst eine `video_file`-Nachricht aus einem Telegram-Desktop JSON-Export."""
    if msg.get("type") != "message" or msg.get("media_type") != "video_file":
        return None
    msg_id = msg.get("id")
    if not isinstance(msg_id, int) or msg_id <= 0:
        return None

    text = flatten_text(msg.get("text")).strip()
    if text:
        first_line = text.splitlines()[0].strip()
        if any(first_line.startswith(prefix) for prefix in _SKIP_PREFIXES):
            return None

    msg_iso = _parse_date_to_iso(str(msg.get("date") or ""))
    file_size = msg.get("file_size")
    file_size_mb = round(float(file_size) / (1024 * 1024), 1) if isinstance(file_size, (int, float)) and file_size > 0 else None
    file_name = str(msg.get("file_name") or "").strip()
    dur_sec = msg.get("duration_seconds")

    # 1. Strukturierte Bot-Captions (Neues Stream-Recording / Neues RSS-Video)
    source = ""
    if "Neues RSS-Video" in text:
        source = "rss"
    elif "Neues Stream-Recording" in text:
        source = "streamrecorder"

    if source:
        part_index = 1
        part_total = 1
        pm = _PART_PAREN_RE.search(text)
        if pm:
            part_index = max(1, int(pm.group(1)))
            part_total = max(part_index, int(pm.group(2)))

        streamer = ""
        m = _FIELD_STREAMER_RE.search(text)
        if m:
            streamer = m.group(1).strip()

        title = ""
        m = _FIELD_TITLE_RE.search(text)
        if m:
            title = m.group(1).strip()

        platform = ""
        m = _FIELD_PLATFORM_RE.search(text)
        if m:
            platform = _parse_platform(m.group(1))
        else:
            cat_m = _FIELD_CATEGORY_RE.search(text)
            if cat_m and "|" in cat_m.group(1):
                platform = _parse_platform(cat_m.group(1).split("|")[-1])

        recorded_at = ""
        m = _FIELD_DATE_RE.search(text)
        if m:
            recorded_at = _parse_date_to_iso(m.group(1))
        if not recorded_at:
            recorded_at = msg_iso

        duration = ""
        m = _FIELD_DURATION_RE.search(text)
        if m:
            cand = m.group(1).strip()
            if cand and cand.upper() != "N/A":
                duration = cand
        if not duration and dur_sec:
            fmt_dur = format_duration_seconds(dur_sec)
            if fmt_dur != "N/A":
                duration = fmt_dur

        size_mb: float | None = None
        m = _FIELD_SIZE_RE.search(text)
        if m:
            size_mb = _parse_size_mb(m.group(1), m.group(2))
        if size_mb is None:
            size_mb = file_size_mb

        recording_id = ""
        m = _FIELD_ID_RE.search(text)
        if m:
            recording_id = (m.group(1) or m.group(2) or "").strip()

        return {
            "message_id": msg_id,
            "source": source,
            "part_index": part_index,
            "part_total": part_total,
            "is_multipart": part_total > 1,
            "streamer": streamer,
            "title": title or "VOD",
            "platform": platform or ("tiktok" if source == "streamrecorder" else ""),
            "recorded_at": recorded_at,
            "finished_at": msg_iso or recorded_at,
            "duration": duration,
            "size_mb": size_mb,
            "part_file_mb": file_size_mb,
            "recording_id": recording_id,
        }

    # 2. Aeltere Uploads (Dateiname oder Text-Zeile parsen)
    first_line = text.splitlines()[0].strip() if text else ""
    stem = os.path.splitext(os.path.basename(file_name))[0].strip() if file_name else ""

    streamer = ""
    platform = ""
    recorded_at = msg_iso
    title = first_line or stem.replace("_", " ").strip() or "VOD"
    part_index = 1
    part_total = 1
    is_multipart = False

    lm = _LEGACY_STREAMREC_RE.match(first_line) or _LEGACY_STREAMREC_RE.match(stem)
    if lm:
        platform = lm.group(1).lower()
        streamer = lm.group(2).strip()
        parsed_dt = _parse_date_to_iso(f"{lm.group(3)} {lm.group(4)}")
        if parsed_dt:
            recorded_at = parsed_dt
        rest = (lm.group(6) or "").replace("_", " ").strip()
        title = rest or f"{streamer} {lm.group(3)}"
        # Auch bei Dateinamen-Match pruefen, ob die Caption auf "Teil X" endet
        tm = _PART_TRAIL_RE.search(first_line)
        if tm:
            part_index = max(1, int(tm.group(1)))
            part_total = max(part_index, int(tm.group(2))) if tm.group(2) else part_index
            is_multipart = True
    else:
        sm = _LEGACY_SHORT_RE.match(first_line)
        if sm:
            streamer = sm.group(1).strip()
            platform = sm.group(2).lower()
            parsed_dt = _parse_date_to_iso(sm.group(3))
            if parsed_dt:
                recorded_at = parsed_dt
            rest = (sm.group(4) or "").strip()
            # "Teil 1" am Ende extrahieren
            tm = _PART_TRAIL_RE.search(rest)
            if tm:
                part_index = max(1, int(tm.group(1)))
                part_total = max(part_index, int(tm.group(2))) if tm.group(2) else part_index
                is_multipart = True
                rest = rest[: tm.start()].strip(" -_")
            title = rest or f"{streamer} {sm.group(3)}"
        else:
            if not platform:
                low_all = f"{first_line} {stem}".lower()
                for needle, canonical in _PLATFORM_KEYWORDS:
                    if needle in low_all:
                        platform = canonical
                        break
            tm = _PART_TRAIL_RE.search(title)
            if tm:
                part_index = max(1, int(tm.group(1)))
                part_total = max(part_index, int(tm.group(2))) if tm.group(2) else part_index
                is_multipart = True
                title = title[: tm.start()].strip(" -_") or title

    duration = format_duration_seconds(dur_sec) if dur_sec else ""
    if duration == "N/A":
        duration = ""

    return {
        "message_id": msg_id,
        "source": "legacy",
        "part_index": part_index,
        "part_total": part_total,
        "is_multipart": is_multipart,
        "streamer": streamer,
        "title": title or "VOD",
        "platform": platform,
        "recorded_at": recorded_at,
        "finished_at": msg_iso or recorded_at,
        "duration": duration,
        "size_mb": file_size_mb,
        "part_file_mb": file_size_mb,
        "recording_id": "",
    }


def _pick_display_name(aliases: list[str]) -> str:
    handles = [a for a in aliases if a.startswith("@")]
    if handles:
        return handles[0]
    return sorted(aliases, key=lambda x: (len(x), x.lower()))[0]


def build_topic_lookup(
    topics_cache: dict[str, dict[str, int]],
    forum_chat_id: str | None = None,
) -> tuple[dict[str, int], dict[int, str]]:
    """Erstellt (normalized_alias -> topic_id, topic_id -> display_name)."""
    chat_map: dict[str, int] = {}
    if forum_chat_id and str(forum_chat_id) in topics_cache:
        chat_map = topics_cache[str(forum_chat_id)]
    elif topics_cache:
        # Alle Chats zusammenfuehren, erster gewinnt bei Gleichstand
        for cmap in topics_cache.values():
            for alias, tid in cmap.items():
                chat_map.setdefault(alias, tid)

    alias_to_tid: dict[str, int] = {}
    grouped: dict[int, list[str]] = {}
    for alias, tid in chat_map.items():
        if not isinstance(tid, int) or tid <= 0:
            continue
        norm = normalize_key(alias)
        if norm:
            alias_to_tid[norm] = tid
        grouped.setdefault(tid, []).append(str(alias).strip())

    tid_to_name = {tid: _pick_display_name(aliases) for tid, aliases in grouped.items() if aliases}
    return alias_to_tid, tid_to_name


def _build_channel_url(channel_id: int, message_id: int, channel_username: str = "") -> str:
    username = (channel_username or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{message_id}"
    cid = str(channel_id).strip()
    if cid.startswith("-100"):
        cid = cid[4:]
    return f"https://t.me/c/{cid}/{message_id}"


def load_and_group_export(
    export_path: Path,
    *,
    alias_to_tid: dict[str, int] | None = None,
    tid_to_name: dict[int, str] | None = None,
    channel_username: str = "",
    forum_chat_id: str = "",
    out_topic_titles: dict[int, str] | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Parst `result.json` und gruppiert mehrteilige Uploads zu `vod_index`-Eintraegen."""
    alias_to_tid = alias_to_tid or {}
    tid_to_name = tid_to_name or {}

    with export_path.open("r", encoding="utf-8") as fh:
        data = json.load(fh)

    chat_type = str(data.get("type") or "").lower()
    chat_id = int(data.get("id") or 0)
    is_forum = "supergroup" in chat_type
    msgs = data.get("messages") or []

    # Forum-Topic-Namen aus `topic_created` Service-Nachrichten ergaenzen
    forum_topic_names: dict[int, str] = {}
    msg_topic_cache: dict[int, int] = {}
    if is_forum:
        for m in msgs:
            if m.get("type") == "service" and m.get("action") == "topic_created":
                tid = int(m.get("id") or 0)
                if tid > 0:
                    title_clean = str(m.get("title") or "").strip()
                    forum_topic_names[tid] = title_clean
                    if out_topic_titles is not None and title_clean:
                        out_topic_titles[tid] = title_clean
                    msg_topic_cache[tid] = tid
        # reply_to-Kette aufloesen
        for m in msgs:
            mid = m.get("id")
            rep = m.get("reply_to_message_id")
            if isinstance(mid, int) and isinstance(rep, int):
                msg_topic_cache[mid] = msg_topic_cache.get(rep, rep)

    raw_items: list[dict[str, Any]] = []
    stats = {
        "total_messages": len(msgs),
        "video_messages": 0,
        "skipped_meta": 0,
        "mapped_topics": 0,
        "unmapped_topics": 0,
        "is_forum": 1 if is_forum else 0,
    }

    for m in msgs:
        parsed = parse_export_video(m)
        if parsed is None:
            if m.get("media_type") == "video_file":
                stats["skipped_meta"] += 1
            continue
        stats["video_messages"] += 1

        tid = 0
        if is_forum:
            rep = m.get("reply_to_message_id")
            if isinstance(rep, int):
                tid = msg_topic_cache.get(rep, rep)
            if tid <= 0:
                tid = 0
        else:
            norm_s = normalize_key(parsed.get("streamer") or "")
            if norm_s and norm_s in alias_to_tid:
                tid = alias_to_tid[norm_s]

        parsed["topic_id"] = tid
        parsed["is_forum"] = is_forum
        raw_items.append(parsed)

    # Mehrteilige Uploads gruppieren
    buckets: dict[tuple[Any, ...], list[dict[str, Any]]] = {}
    for item in raw_items:
        tid = int(item["topic_id"])
        rec_id = str(item.get("recording_id") or "").strip()
        if rec_id:
            gkey: tuple[Any, ...] = ("id", tid, item["source"], rec_id)
        elif item.get("is_multipart"):
            day = str(item.get("recorded_at") or item.get("finished_at") or "")[:10]
            gkey = ("part", tid, normalize_key(item.get("streamer") or ""), normalize_key(item.get("title") or ""), day)
        else:
            gkey = ("msg", tid, int(item["message_id"]))
        buckets.setdefault(gkey, []).append(item)

    entries: list[dict[str, Any]] = []
    for parts in buckets.values():
        parts.sort(key=lambda p: (int(p.get("part_index") or 1), int(p["message_id"])))
        primary = parts[0]
        tid = int(primary["topic_id"])
        primary_mid = int(primary["message_id"])
        mids = sorted({int(p["message_id"]) for p in parts})

        streamer = next((p["streamer"] for p in parts if p.get("streamer")), "")
        topic_name = tid_to_name.get(tid) or forum_topic_names.get(tid) or streamer or ""
        title = next((p["title"] for p in parts if p.get("title") and p["title"] != "VOD"), primary.get("title") or "VOD")
        platform = next((p["platform"] for p in parts if p.get("platform")), "")
        duration = next((p["duration"] for p in parts if p.get("duration")), "")
        recorded_at = next((p["recorded_at"] for p in parts if p.get("recorded_at")), "")
        finished_at = max((p.get("finished_at") or "" for p in parts), default=recorded_at)
        source = next((p["source"] for p in parts if p.get("source")), "")
        rec_id = next((p["recording_id"] for p in parts if p.get("recording_id")), "")

        size_mb = primary.get("size_mb")
        if len(parts) > 1:
            part_sizes = [p.get("part_file_mb") for p in parts if p.get("part_file_mb")]
            if part_sizes and len(part_sizes) == len(parts):
                summed = round(sum(float(s) for s in part_sizes), 1)
                if not size_mb or size_mb < summed * 0.8:
                    size_mb = summed

        direct_url = "" if is_forum else _build_channel_url(chat_id, primary_mid, channel_username)
        effective_chat = forum_chat_id if is_forum else f"-100{chat_id}"
        entry_key = f"{source}:{rec_id}" if rec_id else f"export:{chat_id}:{primary_mid}"

        if tid > 0:
            stats["mapped_topics"] += 1
        else:
            stats["unmapped_topics"] += 1

        entries.append({
            "key": entry_key,
            "job_id": rec_id or f"msg-{primary_mid}",
            "forum_chat_id": str(effective_chat),
            "topic_id": tid,
            "message_id": primary_mid,
            "message_ids": mids,
            "streamer": streamer or topic_name,
            "topic_name": topic_name,
            "title": title,
            "platform": platform,
            "duration": duration,
            "size_mb": size_mb,
            "recorded_at": recorded_at,
            "finished_at": finished_at or recorded_at,
            "source": source,
            "direct_url": direct_url,
            "recording_id": rec_id,
        })

    entries.sort(key=lambda e: (e.get("finished_at") or "", int(e["message_id"])), reverse=True)
    stats["grouped_vods"] = len(entries)
    return entries, stats


def import_export(
    export_path: Path,
    db_path: Path,
    *,
    channel_username: str = "",
    forum_chat_id: str = "",
    dry_run: bool = False,
    rebuild_fts: bool = True,
    verbose: bool = False,
) -> dict[str, int]:
    alias_to_tid: dict[str, int] = {}
    tid_to_name: dict[int, str] = {}
    existing_rec_ids: set[str] = set()
    db: StateDB | None = None

    if db_path.exists() or not dry_run:
        db = StateDB(str(db_path))
        alias_to_tid, tid_to_name = build_topic_lookup(db.load_topics(), forum_chat_id or None)
        # Bereits nativ aus dem Forum indexierte recording_ids merken (ohne direct_url)
        with db._lock:
            rows = db._conn.execute(
                "SELECT job_id, direct_url FROM vod_index WHERE job_id IS NOT NULL AND job_id != ''"
            ).fetchall()
        for row in rows:
            if not (row["direct_url"] or "").strip():
                existing_rec_ids.add(str(row["job_id"]).strip())

    discovered_titles: dict[int, str] = {}
    entries, stats = load_and_group_export(
        export_path,
        alias_to_tid=alias_to_tid,
        tid_to_name=tid_to_name,
        channel_username=channel_username,
        forum_chat_id=forum_chat_id,
        out_topic_titles=discovered_titles,
    )
    stats["topic_titles_found"] = len(discovered_titles)

    to_write: list[dict[str, Any]] = []
    skipped_existing = 0
    for entry in entries:
        rec_id = str(entry.get("recording_id") or "").strip()
        if entry.get("direct_url") and rec_id and rec_id in existing_rec_ids:
            skipped_existing += 1
            continue
        to_write.append(entry)

    stats["skipped_existing_forum"] = skipped_existing
    stats["written"] = len(to_write)

    if dry_run:
        if db is not None:
            db.close()
        return stats

    assert db is not None
    try:
        with db._lock:
            for entry in to_write:
                db._conn.execute(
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
                        int(entry["topic_id"]),
                        int(entry["message_id"]),
                        json.dumps(entry.get("message_ids") or [entry["message_id"]], ensure_ascii=False),
                        str(entry.get("streamer") or ""),
                        str(entry.get("topic_name") or ""),
                        str(entry.get("title") or "VOD"),
                        str(entry.get("platform") or ""),
                        str(entry.get("duration") or ""),
                        entry.get("size_mb"),
                        str(entry.get("recorded_at") or ""),
                        str(entry.get("finished_at") or ""),
                        str(entry.get("source") or ""),
                        str(entry.get("direct_url") or ""),
                    ),
                )
            db._conn.commit()
            if discovered_titles:
                target_chat = str(forum_chat_id or (entries[0]["forum_chat_id"] if entries else ""))
                if target_chat:
                    for tid, t_title in discovered_titles.items():
                        db.set_topic_title(target_chat, tid, t_title)
            if rebuild_fts:
                try:
                    db._conn.execute("INSERT INTO vod_index_fts(vod_index_fts) VALUES('rebuild')")
                    db._conn.commit()
                except Exception:
                    pass
    finally:
        db.close()

    return stats


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Importiert einen Telegram-Desktop JSON-Export (result.json) in SQLite vod_index (inkl. FTS5)."
    )
    parser.add_argument("export_file", type=Path, help="Pfad zu result.json")
    parser.add_argument(
        "--db",
        type=Path,
        default=Path(os.getenv("STATE_DB_FILE") or "vod-uploader/state_data/state.db"),
        help="Pfad zu state.db",
    )
    parser.add_argument("--channel-username", default="", help="Optional: oeffentlicher Username des Upload-Channels")
    parser.add_argument("--forum-chat-id", default=os.getenv("TELEGRAM_FORUM_CHAT_ID", ""), help="Optional: Forum-Chat-ID")
    parser.add_argument("--dry-run", action="store_true", help="Nur parsen und Statistik ausgeben")
    parser.add_argument("--no-rebuild-fts", action="store_true", help="FTS5-Rebuild ueberspringen")
    parser.add_argument("--verbose", action="store_true", help="Beispiel-Eintraege anzeigen")
    args = parser.parse_args()

    if not args.export_file.exists():
        print(f"FEHLER: Datei nicht gefunden: {args.export_file}", file=sys.stderr)
        return 1

    stats = import_export(
        args.export_file,
        args.db,
        channel_username=args.channel_username,
        forum_chat_id=args.forum_chat_id,
        dry_run=args.dry_run,
        rebuild_fts=not args.no_rebuild_fts,
        verbose=args.verbose,
    )
    print(json.dumps(stats, indent=2, ensure_ascii=False))
    if args.dry_run:
        print("[DRY-RUN] Keine Aenderungen an state.db vorgenommen.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
