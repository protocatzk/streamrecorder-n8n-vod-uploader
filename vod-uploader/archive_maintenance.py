"""Archiv-Pflege-Kernlogik fuer vod_uploader und scripts/archive_tools.py (stdlib-only).

Beinhaltet:
- Strengen, asynchron ausfuehrbaren Duplikat-Scanner mit persistenter SQLite-Tabelle
  (`archive_duplicate_pairs`, Status: open / ignored / resolved).
- Gruppierung & Zuordnung von ungemappten VODs (`topic_id = 0`) auf bestehende Topics.
- Sicheres Entfernen einzelner Eintraege aus `vod_index` (inkl. FTS5-Trigger-Sync).
"""

from __future__ import annotations

import json
import re
import sqlite3
from datetime import datetime, timezone
from typing import Any, Optional

GENERIC_TITLES = frozenset({
    "", "vod", "stream", "live", "livestream", "recording", "video", "untitled",
})
_DATE_ONLY_RE = re.compile(r"^\d{2,4}[-./]\d{2}[-./]\d{2,4}(?:\s+\d{2}[-:]\d{2}(?:[-:]\d{2})?)?$")


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_key(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9]", "", str(text or "")).lower()


def _iso_to_epoch(value: str) -> float:
    if not value:
        return 0.0
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _iso_to_date(value: str) -> str:
    text = str(value or "").strip()
    if len(text) >= 10 and text[4] == "-" and text[7] == "-":
        return text[:10]
    try:
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except Exception:
        return ""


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


def is_generic_title(title: str) -> bool:
    raw = str(title or "").strip()
    if not raw:
        return True
    if _DATE_ONLY_RE.match(raw):
        return True
    norm = normalize_key(raw)
    if len(norm) < 4 or norm in GENERIC_TITLES:
        return True
    return False


def _pick_display_name(aliases: list[str]) -> str:
    handles = [a for a in aliases if a.startswith("@")]
    if handles:
        return handles[0]
    return sorted(aliases, key=lambda x: (len(x), x.lower()))[0]


def build_topic_display_lookup(
    db,
    chat_id: str,
) -> tuple[dict[int, str], list[tuple[int, str, str]]]:
    topics = db.load_topics().get(str(chat_id), {})
    titles = db.load_topic_titles(str(chat_id)).get(str(chat_id), {})
    grouped: dict[int, list[str]] = {}
    candidates: list[tuple[int, str, str]] = []
    for alias, tid in topics.items():
        if isinstance(tid, int) and tid > 0:
            grouped.setdefault(tid, []).append(str(alias))
    tid_to_name: dict[int, str] = {}
    for tid, aliases in grouped.items():
        disp = titles.get(tid) or _pick_display_name(aliases)
        tid_to_name[tid] = disp
        for alias in aliases:
            candidates.append((tid, disp, normalize_key(alias)))
    for tid, title in titles.items():
        if tid not in tid_to_name:
            tid_to_name[tid] = title
            candidates.append((tid, title, normalize_key(title)))
    return tid_to_name, candidates


def list_topics_for_dropdown(db, chat_id: str) -> list[dict[str, Any]]:
    tid_to_name, _ = build_topic_display_lookup(db, str(chat_id))
    return sorted(
        ({"topic_id": tid, "display_name": name} for tid, name in tid_to_name.items()),
        key=lambda x: x["display_name"].lower(),
    )


def _suggest_topic(
    name: str,
    candidates: list[tuple[int, str, str]],
) -> dict[str, Any] | None:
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
            best = (rank, {"topic_id": tid, "display_name": disp, "exact": rank[0] == 0})
    return best[1] if best else None


def _build_entry_url(item: dict[str, Any], channel_username: str = "") -> str:
    direct = str(item.get("direct_url") or "").strip()
    if direct:
        return direct
    tid = int(item.get("topic_id") or 0)
    mid = int(item.get("message_id") or 0)
    if tid > 0 and mid > 0:
        uname = str(channel_username or "").strip().lstrip("@")
        if uname:
            return f"https://t.me/{uname}/{tid}/{mid}"
        chat_id = str(item.get("forum_chat_id") or "").strip()
        if chat_id.startswith("-100"):
            chat_id = chat_id[4:]
        if chat_id:
            return f"https://t.me/c/{chat_id}/{tid}/{mid}"
    return ""


def _parse_msg_ids(raw_json: str, fallback_mid: int) -> list[int]:
    try:
        parsed = json.loads(raw_json or "[]")
    except (TypeError, json.JSONDecodeError):
        parsed = []
    out = [int(m) for m in parsed if isinstance(m, int) and m > 0]
    if not out and fallback_mid > 0:
        out = [int(fallback_mid)]
    return out


def _serialize_side(item: dict[str, Any], channel_username: str = "") -> dict[str, Any]:
    mid = int(item.get("message_id") or 0)
    return {
        "topic_id": int(item.get("topic_id") or 0),
        "message_id": mid,
        "message_ids": _parse_msg_ids(item.get("message_ids_json") or "[]", mid),
        "forum_chat_id": str(item.get("forum_chat_id") or ""),
        "streamer": str(item.get("streamer") or ""),
        "topic_name": str(item.get("topic_name") or ""),
        "title": str(item.get("title") or "VOD"),
        "platform": str(item.get("platform") or ""),
        "source": str(item.get("source") or ""),
        "duration": str(item.get("duration") or ""),
        "size_mb": round(float(item["size_mb"]), 1) if item.get("size_mb") not in (None, "", "N/A") else None,
        "date_ymd": _iso_to_date(item.get("recorded_at") or item.get("finished_at") or ""),
        "direct_url": str(item.get("direct_url") or ""),
        "url": _build_entry_url(item, channel_username=channel_username),
    }


def scan_duplicates(
    db,
    *,
    cross_source_only: bool = True,
    window_hours: float = 24.0,
    duration_tolerance_sec: float = 120.0,
    size_tolerance_pct: float = 10.0,
    channel_username: str = "",
) -> dict[str, Any]:
    """Scannt vod_index und persistiert gefundene Paare in archive_duplicate_pairs.

    Bestehende Status-Eintraege (`ignored`, `resolved`) bleiben bei erneuten Scans erhalten.
    """
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT topic_id, message_id, message_ids_json, forum_chat_id,
                   streamer, topic_name, title, platform, source,
                   duration, size_mb, recorded_at, finished_at, direct_url
            FROM vod_index
            """
        ).fetchall()

    by_streamer: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        item = dict(row)
        s_norm = normalize_key(item.get("streamer") or item.get("topic_name") or "")
        if len(s_norm) < 2:
            continue
        ts = _iso_to_epoch(item.get("recorded_at") or item.get("finished_at") or "")
        if ts <= 0:
            continue
        item["_ts"] = ts
        item["_dur"] = _parse_duration_sec(item.get("duration"))
        try:
            item["_sz"] = float(item.get("size_mb") or 0.0)
        except (TypeError, ValueError):
            item["_sz"] = 0.0
        item["_title_norm"] = "" if is_generic_title(item.get("title") or "") else normalize_key(item.get("title") or "")
        item["_src"] = str(item.get("source") or "").strip().lower()
        by_streamer.setdefault(s_norm, []).append(item)

    window_sec = max(3600.0, float(window_hours) * 3600.0)
    dur_tol = max(15.0, float(duration_tolerance_sec))
    sz_ratio = max(0.01, min(0.5, float(size_tolerance_pct) / 100.0))

    found: dict[str, dict[str, Any]] = {}
    for s_norm, items in by_streamer.items():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: x["_ts"])
        for i in range(len(items)):
            a = items[i]
            id_a = (int(a["topic_id"]), int(a["message_id"]))
            for j in range(i + 1, len(items)):
                b = items[j]
                diff_t = b["_ts"] - a["_ts"]
                if diff_t > window_sec:
                    break
                cross = a["_src"] != b["_src"]
                if cross_source_only and not cross:
                    continue

                dur_both = a["_dur"] > 0 and b["_dur"] > 0
                dur_ok = dur_both and abs(a["_dur"] - b["_dur"]) <= dur_tol
                sz_both = a["_sz"] > 0 and b["_sz"] > 0
                sz_ok = sz_both and (abs(a["_sz"] - b["_sz"]) / max(a["_sz"], b["_sz"])) <= sz_ratio
                same_title = bool(a["_title_norm"] and a["_title_norm"] == b["_title_norm"])

                reason = ""
                if dur_ok and (not sz_both or sz_ok):
                    reason = "duration+size" if sz_both else "duration"
                elif same_title and (sz_ok or diff_t <= 3600.0):
                    reason = "title+size" if sz_ok else "title+time"
                else:
                    continue

                id_b = (int(b["topic_id"]), int(b["message_id"]))
                first, second = (a, b) if id_a < id_b else (b, a)
                pair_key = f"{first['topic_id']}:{first['message_id']}|{second['topic_id']}:{second['message_id']}"
                if pair_key in found:
                    continue
                found[pair_key] = {
                    "pair_key": pair_key,
                    "streamer": str(first.get("streamer") or second.get("streamer") or s_norm),
                    "cross_source": 1 if cross else 0,
                    "diff_hours": round(abs(diff_t) / 3600.0, 2),
                    "diff_sec": round(abs(a["_dur"] - b["_dur"]), 0) if dur_both else None,
                    "reason": reason,
                    "a_topic_id": int(first["topic_id"]),
                    "a_message_id": int(first["message_id"]),
                    "b_topic_id": int(second["topic_id"]),
                    "b_message_id": int(second["message_id"]),
                    "payload_json": json.dumps(
                        {
                            "a": _serialize_side(first, channel_username=channel_username),
                            "b": _serialize_side(second, channel_username=channel_username),
                        },
                        ensure_ascii=False,
                    ),
                }

    now = _utcnow()
    inserted = 0
    preserved = 0
    with db._lock:
        db._conn.execute("BEGIN IMMEDIATE")
        try:
            existing_rows = db._conn.execute(
                "SELECT pair_key, status FROM archive_duplicate_pairs"
            ).fetchall()
            existing_status = {str(r["pair_key"]): str(r["status"]) for r in existing_rows}

            for pair_key, entry in found.items():
                prev_status = existing_status.get(pair_key)
                if prev_status is not None:
                    db._conn.execute(
                        """
                        UPDATE archive_duplicate_pairs
                        SET streamer=?, cross_source=?, diff_hours=?, diff_sec=?,
                            reason=?, payload_json=?, updated_at=?
                        WHERE pair_key=?
                        """,
                        (
                            entry["streamer"], entry["cross_source"], entry["diff_hours"],
                            entry["diff_sec"], entry["reason"], entry["payload_json"],
                            now, pair_key,
                        ),
                    )
                    if prev_status != "open":
                        preserved += 1
                else:
                    db._conn.execute(
                        """
                        INSERT INTO archive_duplicate_pairs (
                            pair_key, status, streamer, cross_source, diff_hours, diff_sec,
                            reason, a_topic_id, a_message_id, b_topic_id, b_message_id,
                            payload_json, detected_at, updated_at
                        ) VALUES (?, 'open', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            pair_key, entry["streamer"], entry["cross_source"], entry["diff_hours"],
                            entry["diff_sec"], entry["reason"], entry["a_topic_id"], entry["a_message_id"],
                            entry["b_topic_id"], entry["b_message_id"], entry["payload_json"],
                            now, now,
                        ),
                    )
                    inserted += 1

            # Alte `open`-Paare entfernen, die nicht mehr matchen
            stale_open = [
                pk for pk, st in existing_status.items()
                if st == "open" and pk not in found
            ]
            if stale_open:
                db._conn.executemany(
                    "DELETE FROM archive_duplicate_pairs WHERE pair_key = ? AND status = 'open'",
                    [(pk,) for pk in stale_open],
                )
            db._conn.commit()
        except Exception:
            db._conn.rollback()
            raise

    cross_cnt = sum(1 for v in found.values() if v["cross_source"])
    summary = {
        "scanned_vods": len(rows),
        "total_pairs": len(found),
        "cross_source_pairs": cross_cnt,
        "new_pairs": inserted,
        "preserved_non_open": preserved,
        "removed_stale_open": len(stale_open),
        "cross_source_only": bool(cross_source_only),
        "window_hours": float(window_hours),
        "duration_tolerance_sec": float(duration_tolerance_sec),
        "size_tolerance_pct": float(size_tolerance_pct),
        "finished_at": now,
    }
    db.set_meta("archive_dup_last_scan", json.dumps(summary, ensure_ascii=False))
    return summary


def list_duplicates(
    db,
    *,
    scope: str = "cross",
    status: str = "open",
    offset: int = 0,
    limit: int = 50,
) -> dict[str, Any]:
    clauses: list[str] = []
    params: list[Any] = []
    if scope == "cross":
        clauses.append("cross_source = 1")
    if status in ("open", "ignored", "resolved"):
        clauses.append("status = ?")
        params.append(status)
    where_sql = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    off = max(0, int(offset))
    lim = max(1, min(200, int(limit)))

    with db._lock:
        total = int(
            db._conn.execute(
                f"SELECT COUNT(*) FROM archive_duplicate_pairs {where_sql}",
                tuple(params),
            ).fetchone()[0]
        )
        counts_rows = db._conn.execute(
            """
            SELECT status, cross_source, COUNT(*) AS cnt
            FROM archive_duplicate_pairs
            GROUP BY status, cross_source
            """
        ).fetchall()
        rows = db._conn.execute(
            f"""
            SELECT * FROM archive_duplicate_pairs
            {where_sql}
            ORDER BY cross_source DESC, detected_at DESC, id DESC
            LIMIT ? OFFSET ?
            """,
            tuple(params + [lim, off]),
        ).fetchall()

    counts = {"open_cross": 0, "open_all": 0, "ignored": 0, "resolved": 0}
    for cr in counts_rows:
        cnt = int(cr["cnt"] or 0)
        st = str(cr["status"])
        if st == "open":
            counts["open_all"] += cnt
            if int(cr["cross_source"]) == 1:
                counts["open_cross"] += cnt
        elif st in counts:
            counts[st] += cnt

    results = []
    for row in rows:
        try:
            payload = json.loads(row["payload_json"] or "{}")
        except json.JSONDecodeError:
            payload = {}
        results.append({
            "id": int(row["id"]),
            "pair_key": str(row["pair_key"]),
            "status": str(row["status"]),
            "streamer": str(row["streamer"]),
            "cross_source": bool(row["cross_source"]),
            "diff_hours": float(row["diff_hours"] or 0.0),
            "diff_sec": float(row["diff_sec"]) if row["diff_sec"] is not None else None,
            "reason": str(row["reason"] or ""),
            "detected_at": str(row["detected_at"] or ""),
            "a": payload.get("a") or {"topic_id": int(row["a_topic_id"]), "message_id": int(row["a_message_id"])},
            "b": payload.get("b") or {"topic_id": int(row["b_topic_id"]), "message_id": int(row["b_message_id"])},
        })

    return {
        "scope": scope,
        "status": status,
        "offset": off,
        "limit": lim,
        "total": total,
        "has_more": (off + len(results)) < total,
        "counts": counts,
        "results": results,
    }


def get_duplicate_pair(db, pair_id: int) -> Optional[dict[str, Any]]:
    with db._lock:
        row = db._conn.execute(
            "SELECT * FROM archive_duplicate_pairs WHERE id = ?",
            (int(pair_id),),
        ).fetchone()
    if not row:
        return None
    try:
        payload = json.loads(row["payload_json"] or "{}")
    except json.JSONDecodeError:
        payload = {}
    return {
        "id": int(row["id"]),
        "pair_key": str(row["pair_key"]),
        "status": str(row["status"]),
        "streamer": str(row["streamer"]),
        "a": payload.get("a") or {"topic_id": int(row["a_topic_id"]), "message_id": int(row["a_message_id"])},
        "b": payload.get("b") or {"topic_id": int(row["b_topic_id"]), "message_id": int(row["b_message_id"])},
    }


def set_duplicate_status(db, pair_id: int, status: str) -> bool:
    if status not in ("open", "ignored", "resolved"):
        raise ValueError("Ungueltiger Status.")
    with db._lock:
        cur = db._conn.execute(
            "UPDATE archive_duplicate_pairs SET status = ?, updated_at = ? WHERE id = ?",
            (status, _utcnow(), int(pair_id)),
        )
        db._conn.commit()
        return cur.rowcount > 0


def remove_vod_from_index(db, topic_id: int, message_id: int) -> dict[str, int]:
    tid = int(topic_id)
    mid = int(message_id)
    now = _utcnow()
    with db._lock:
        cur = db._conn.execute(
            "DELETE FROM vod_index WHERE topic_id = ? AND message_id = ?",
            (tid, mid),
        )
        cur_pairs = db._conn.execute(
            """
            UPDATE archive_duplicate_pairs
            SET status = 'resolved', updated_at = ?
            WHERE status = 'open'
              AND ((a_topic_id = ? AND a_message_id = ?) OR (b_topic_id = ? AND b_message_id = ?))
            """,
            (now, tid, mid, tid, mid),
        )
        db._conn.commit()
    return {
        "deleted_vods": int(cur.rowcount),
        "resolved_pairs": int(cur_pairs.rowcount),
    }


def list_unmapped_streamers(
    db,
    chat_id: str,
    *,
    limit: int = 100,
    channel_username: str = "",
) -> dict[str, Any]:
    _, candidates = build_topic_display_lookup(db, str(chat_id))
    with db._lock:
        rows = db._conn.execute(
            """
            SELECT topic_id, message_id, forum_chat_id, streamer, topic_name,
                   platform, source, size_mb, recorded_at, finished_at, direct_url
            FROM vod_index
            WHERE topic_id = 0
            """
        ).fetchall()

    buckets: dict[str, dict[str, Any]] = {}
    for row in rows:
        item = dict(row)
        raw_name = str(item.get("streamer") or item.get("topic_name") or "").strip()
        norm = normalize_key(raw_name) or "(unbekannt)"
        b = buckets.get(norm)
        if b is None:
            b = {
                "key": norm,
                "name": raw_name or "(unbekannt)",
                "count": 0,
                "size_mb": 0.0,
                "last_date": "",
                "platforms": set(),
                "sources": set(),
                "sample_url": _build_entry_url(item, channel_username=channel_username),
            }
            buckets[norm] = b
        b["count"] += 1
        try:
            b["size_mb"] += float(item.get("size_mb") or 0.0)
        except (TypeError, ValueError):
            pass
        d = _iso_to_date(item.get("recorded_at") or item.get("finished_at") or "")
        if d > b["last_date"]:
            b["last_date"] = d
            b["sample_url"] = _build_entry_url(item, channel_username=channel_username) or b["sample_url"]
        plat = str(item.get("platform") or "").strip().lower()
        if plat:
            b["platforms"].add(plat)
        src = str(item.get("source") or "").strip().lower()
        if src:
            b["sources"].add(src)

    top = sorted(buckets.values(), key=lambda x: (-x["count"], x["name"].lower()))[:max(1, min(500, int(limit)))]
    results = []
    for b in top:
        results.append({
            "key": b["key"],
            "name": b["name"],
            "count": b["count"],
            "size_mb": round(b["size_mb"], 1),
            "last_date": b["last_date"],
            "platforms": sorted(b["platforms"]),
            "sources": sorted(b["sources"]),
            "sample_url": b["sample_url"],
            "suggested_topic": _suggest_topic(b["name"], candidates) if b["key"] != "(unbekannt)" else None,
        })
    return {
        "total_unmapped_vods": len(rows),
        "unique_streamers": len(buckets),
        "results": results,
    }


def map_unmapped_alias(
    db,
    chat_id: str,
    alias: str,
    topic_id: int,
    *,
    topic_manager=None,
    dry_run: bool = False,
    rebuild_fts: bool = True,
) -> dict[str, Any]:
    cid = str(chat_id or "").strip()
    clean_alias = str(alias or "").strip()
    tid = int(topic_id)
    norm_target = normalize_key(clean_alias)
    if not cid:
        raise ValueError("Kein chat_id gefunden.")
    if not clean_alias or not norm_target or tid <= 0:
        raise ValueError("Ungueltiger Alias oder topic_id.")

    tid_to_name, _ = build_topic_display_lookup(db, cid)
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
            if topic_manager is not None:
                topic_manager.add_alias(cid, clean_alias, tid)
            else:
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
            if rebuild_fts and updated > 0:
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


def get_last_scan_meta(db) -> Optional[dict[str, Any]]:
    raw = db.get_meta("archive_dup_last_scan")
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return None


_AUTO_SKIP_MARKERS = (
    "Neues Stream-Recording",
    "Neues RSS-Video",
    "VOD-Übersicht",
    "Tages-Digest",
    "Wochen-Digest",
)

_MANUAL_PLATFORM_KEYWORDS = (
    ("tiktok", "tiktok"),
    ("twitch", "twitch"),
    ("kick", "kick"),
    ("youtube", "youtube"),
    ("youtu.be", "youtube"),
    ("twitter", "x"),
    ("instagram", "instagram"),
    ("facebook", "facebook"),
    ("vimeo", "vimeo"),
    ("reddit", "reddit"),
    ("streamable", "streamable"),
    ("odysee", "odysee"),
    ("rumble", "rumble"),
    ("dailymotion", "dailymotion"),
)

_LEGACY_FILE_RE = re.compile(
    r"^(tiktok|twitch|kick)_(@?[A-Za-z0-9._-]+?)_(\d{4}-\d{2}-\d{2})[ _](\d{2}-\d{2}-\d{2})"
    r"(?:_(\d{3,4}p))?(?:_(.+))?$",
    re.IGNORECASE,
)


def _fmt_duration(seconds: Any) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return ""
    if total <= 0:
        return ""
    h, rest = divmod(total, 3600)
    m, s = divmod(rest, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def should_skip_manual_message(caption: str) -> bool:
    text = str(caption or "").strip()
    if not text:
        return False
    return any(marker in text for marker in _AUTO_SKIP_MARKERS)


def has_vod_index_entry(db, topic_id: int, message_id: int) -> bool:
    with db._lock:
        row = db._conn.execute(
            "SELECT 1 FROM vod_index WHERE topic_id = ? AND message_id = ?",
            (int(topic_id), int(message_id)),
        ).fetchone()
    return row is not None


def build_manual_vod_entry(
    db,
    *,
    forum_chat_id: str,
    topic_id: int,
    message_id: int,
    caption: str = "",
    file_name: str = "",
    duration_sec: float = 0.0,
    size_bytes: int = 0,
    msg_date_iso: str = "",
) -> dict[str, Any]:
    """Erstellt einen vod_index-Eintrag fuer manuell in Telegram gepostete Videos."""
    cid = str(forum_chat_id or "").strip()
    tid = int(topic_id)
    mid = int(message_id)
    text = str(caption or "").strip()
    first_line = text.splitlines()[0].strip() if text else ""
    base_name = re.sub(r"\.[A-Za-z0-9]{2,5}$", "", str(file_name or "").strip())

    topic_name = ""
    if tid > 0 and db is not None:
        tid_to_name, _ = build_topic_display_lookup(db, cid)
        topic_name = tid_to_name.get(tid, "")

    streamer = topic_name
    platform = ""
    recorded_at = str(msg_date_iso or "").strip() or _utcnow()
    title = first_line or base_name.replace("_", " ").strip() or "VOD"

    lm = _LEGACY_FILE_RE.match(first_line) or _LEGACY_FILE_RE.match(base_name)
    if lm:
        platform = lm.group(1).lower()
        if not streamer:
            streamer = lm.group(2).strip()
        try:
            dt = datetime.strptime(f"{lm.group(3)} {lm.group(4)}", "%Y-%m-%d %H-%M-%S").replace(tzinfo=timezone.utc)
            recorded_at = dt.isoformat(timespec="seconds")
        except ValueError:
            pass
        rest = (lm.group(6) or "").replace("_", " ").strip()
        title = rest or f"{streamer or lm.group(2).strip()} {lm.group(3)}"
    else:
        haystack = f"{first_line} {base_name}".lower()
        for needle, canonical in _MANUAL_PLATFORM_KEYWORDS:
            if needle in haystack:
                platform = canonical
                break

    size_mb = round(float(size_bytes) / (1024.0 * 1024.0), 1) if size_bytes and size_bytes > 0 else None
    finished_at = str(msg_date_iso or "").strip() or recorded_at

    return {
        "key": f"manual:{cid}:{tid}:{mid}",
        "job_id": f"manual-{mid}",
        "forum_chat_id": cid,
        "topic_id": tid,
        "message_id": mid,
        "message_ids": [mid],
        "streamer": streamer or topic_name,
        "topic_name": topic_name,
        "title": title[:240] or "VOD",
        "platform": platform,
        "duration": _fmt_duration(duration_sec),
        "size_mb": size_mb,
        "recorded_at": recorded_at,
        "finished_at": finished_at,
        "source": "manual",
    }
