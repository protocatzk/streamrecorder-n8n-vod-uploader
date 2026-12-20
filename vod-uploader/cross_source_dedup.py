"""Cross-Source-Duplikaterkennung zwischen Streamrecorder und RSS (#14).

Prueft eingehende Jobs gegen aktive/offene Jobs der jeweils anderen Quelle sowie
gegen kuerzlich archivierte VODs im Index (normalisierter Streamer/Topic,
Aufnahme-/Veroeffentlichungsdatum und Videodauer).
"""

from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from typing import Any, Iterable

VALID_DEDUP_MODES = ("off", "warn", "skip")


def normalize_dedup_mode(raw: str | None) -> str:
    val = str(raw or "warn").strip().lower()
    return val if val in VALID_DEDUP_MODES else "warn"


def normalize_name(text: str | None) -> str:
    return re.sub(r"[^a-z0-9]", "", str(text or "").lower())


def infer_source(entry: dict[str, Any]) -> str:
    src = str(entry.get("source") or "").strip().lower()
    if src:
        return src
    key = str(entry.get("key") or "").strip().lower()
    if key.startswith("rss:") or key.startswith("rss_"):
        return "rss"
    if key.startswith("streamrecorder:") or key.startswith("streamrecorder_"):
        return "streamrecorder"
    return ""


def parse_timestamp(raw: Any) -> float | None:
    if raw is None or raw == "":
        return None
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else None
    text = str(raw).strip()
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except ValueError:
        pass
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            dt = datetime.strptime(text[:19], fmt).replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def parse_duration_seconds(raw: Any) -> float | None:
    if raw is None or raw == "" or str(raw).strip().upper() == "N/A":
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        return val if val > 0 else None
    text = str(raw).strip().lower()
    if not text:
        return None
    if text.isdigit():
        val = float(text)
        return val if val > 0 else None
    # HH:MM:SS or MM:SS
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return None
        if len(nums) == 3:
            total = nums[0] * 3600 + nums[1] * 60 + nums[2]
            return total if total > 0 else None
        if len(nums) == 2:
            total = nums[0] * 60 + nums[1]
            return total if total > 0 else None
    # e.g. "2h 15m 10s"
    total = 0.0
    matched = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*([hms])", text):
        matched = True
        val = float(num)
        if unit == "h":
            total += val * 3600
        elif unit == "m":
            total += val * 60
        elif unit == "s":
            total += val
    if matched and total > 0:
        return total
    return None


def _title_tokens(text: str | None) -> set[str]:
    return {
        tok
        for tok in re.findall(r"[a-z0-9äöüß]+", str(text or "").lower())
        if len(tok) >= 3
    }


def title_similarity(a: str | None, b: str | None) -> float:
    ta = _title_tokens(a)
    tb = _title_tokens(b)
    if not ta or not tb:
        return 0.0
    return len(ta & tb) / len(ta | tb)


def _streamer_keys(entry: dict[str, Any]) -> set[str]:
    keys: set[str] = set()
    for field in ("streamer", "topic_name", "channel"):
        norm = normalize_name(entry.get(field))
        if norm:
            keys.add(norm)
    return keys


def _entry_timestamp(entry: dict[str, Any]) -> float | None:
    for field in ("recorded_at", "published", "finished_at", "created_at"):
        ts = parse_timestamp(entry.get(field))
        if ts is not None:
            return ts
    return None


def match_cross_source_candidate(
    incoming: dict[str, Any],
    existing: dict[str, Any],
    *,
    window_hours: int = 24,
    duration_tolerance_sec: int = 180,
    duration_tolerance_pct: float = 0.05,
) -> dict[str, Any] | None:
    """Prueft, ob zwei Eintraege aus unterschiedlichen Quellen derselbe Stream sind."""
    inc_key = str(incoming.get("key") or "")
    ext_key = str(existing.get("key") or "")
    if inc_key and ext_key and inc_key == ext_key:
        return None

    inc_source = infer_source(incoming)
    ext_source = infer_source(existing)
    if not inc_source or not ext_source or inc_source == ext_source:
        return None

    # 1. Streamer / Topic muss uebereinstimmen
    inc_tid = incoming.get("topic_id")
    ext_tid = existing.get("topic_id")
    same_topic = (
        isinstance(inc_tid, int)
        and isinstance(ext_tid, int)
        and inc_tid > 0
        and inc_tid == ext_tid
    )
    same_name = bool(_streamer_keys(incoming) & _streamer_keys(existing))
    if not (same_topic or same_name):
        return None

    # 2. Zeitfenster pruefen
    inc_ts = _entry_timestamp(incoming)
    ext_ts = _entry_timestamp(existing)
    if inc_ts is None or ext_ts is None:
        return None
    time_diff_sec = abs(inc_ts - ext_ts)
    max_window_sec = max(3600, int(window_hours) * 3600)
    if time_diff_sec > max_window_sec:
        return None

    # 3. Dauer (oder starker Titel-/Zeit-Match falls eine Dauer fehlt)
    inc_dur = parse_duration_seconds(incoming.get("duration"))
    ext_dur = parse_duration_seconds(existing.get("duration"))
    sim = title_similarity(incoming.get("title"), existing.get("title"))

    reason_parts = [f"gleicher {'Topic' if same_topic else 'Streamer'}", f"Zeitdiff {round(time_diff_sec / 3600, 1)}h"]
    duration_diff_sec: float | None = None
    if inc_dur is not None and ext_dur is not None:
        duration_diff_sec = abs(inc_dur - ext_dur)
        allowed = max(float(duration_tolerance_sec), min(inc_dur, ext_dur) * float(duration_tolerance_pct))
        if duration_diff_sec > allowed:
            return None
        reason_parts.append(f"Dauerdiff {int(round(duration_diff_sec))}s")
    else:
        # Ohne beidseitige Dauer konservativ bleiben, um Fehlalarme zu vermeiden
        if sim < 0.6 and time_diff_sec > 7200:
            return None
        if sim >= 0.6:
            reason_parts.append(f"Titel-Ähnlichkeit {int(round(sim * 100))}%")
        else:
            reason_parts.append("sehr nahes Zeitfenster (ohne Dauer)")

    return {
        "existing_key": ext_key,
        "existing_job_id": existing.get("job_id") or "",
        "existing_source": ext_source,
        "existing_title": existing.get("title") or "",
        "existing_streamer": existing.get("streamer") or existing.get("topic_name") or "",
        "time_diff_hours": round(time_diff_sec / 3600, 2),
        "duration_diff_sec": int(round(duration_diff_sec)) if duration_diff_sec is not None else None,
        "title_similarity": round(sim, 2),
        "reason": ", ".join(reason_parts),
    }


def read_recent_vod_index_jsonl(path: str, limit: int = 200) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    items: list[dict[str, Any]] = []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                    if isinstance(obj, dict):
                        items.append(obj)
                except json.JSONDecodeError:
                    continue
    except OSError:
        return []
    return list(reversed(items[-max(1, int(limit)):]))


def find_cross_source_duplicate(
    incoming: dict[str, Any],
    *,
    candidates: Iterable[dict[str, Any]],
    window_hours: int = 24,
    duration_tolerance_sec: int = 180,
) -> dict[str, Any] | None:
    """Gibt den besten Cross-Source-Treffer zurueck oder None."""
    best: dict[str, Any] | None = None
    best_score: tuple[float, float] | None = None
    for cand in candidates:
        hit = match_cross_source_candidate(
            incoming,
            cand,
            window_hours=window_hours,
            duration_tolerance_sec=duration_tolerance_sec,
        )
        if not hit:
            continue
        score = (hit["time_diff_hours"], -hit["title_similarity"])
        if best_score is None or score < best_score:
            best_score = score
            best = hit
    return best
