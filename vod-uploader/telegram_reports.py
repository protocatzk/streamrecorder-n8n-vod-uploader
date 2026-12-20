"""Angepinnte Topic-Uebersichtsnachrichten und optionaler Telegram-Digest (Issue #15).

- TopicIndexManager pflegt pro Forum-Topic eine angepinnte HTML-Nachricht mit Links
  zu den letzten N archivierten VODs (aus SQLite oder vod_index.jsonl).
- DigestScheduler sendet optional einen kompakten Tages- oder Wochen-Digest per
  Telegram (archivierte VODs, Gesamtgroesse, Fehler/Retries, freier Speicher, Cookie-Status).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from auth_utils import build_topic_link
from media_utils import escape_html

logger = logging.getLogger("vod_uploader.telegram_reports")

TELEGRAM_MAX_MESSAGE_LEN = 4096
DEFAULT_TOPIC_INDEX_LIMIT = 15
LOW_DISK_FREE_BYTES = 5 * 1024 * 1024 * 1024  # 5 GiB
LOW_DISK_FREE_PCT = 10.0

try:
    from telethon.errors import (
        ChatAdminRequiredError,
        MessageDeleteForbiddenError,
        MessageIdInvalidError,
        MessageNotModifiedError,
    )
except ImportError:  # pragma: no cover - Test-Stubs ohne echte telethon.errors
    ChatAdminRequiredError = ()
    MessageDeleteForbiddenError = ()
    MessageIdInvalidError = ()
    MessageNotModifiedError = ()


def _is_not_modified_error(exc: Exception) -> bool:
    return (
        (MessageNotModifiedError and isinstance(exc, MessageNotModifiedError))
        or type(exc).__name__ == "MessageNotModifiedError"
    )


def _is_missing_message_error(exc: Exception) -> bool:
    return (
        (
            (MessageIdInvalidError and isinstance(exc, MessageIdInvalidError))
            or (MessageDeleteForbiddenError and isinstance(exc, MessageDeleteForbiddenError))
        )
        or type(exc).__name__ in ("MessageIdInvalidError", "MessageDeleteForbiddenError", "MessageEmptyError")
    )


def _is_pin_permission_error(exc: Exception) -> bool:
    return (
        (ChatAdminRequiredError and isinstance(exc, ChatAdminRequiredError))
        or type(exc).__name__ in ("ChatAdminRequiredError", "RightForbiddenError")
    )


def _coerce_chat_ref(chat_id: int | str) -> int | str:
    text = str(chat_id).strip()
    if text.lstrip("-").isdigit():
        return int(text)
    return text


def format_size_mb(size_mb: float | int | None) -> str:
    if size_mb in (None, "", "N/A"):
        return ""
    try:
        val = float(size_mb)
    except (TypeError, ValueError):
        return ""
    if val <= 0:
        return ""
    if val >= 1024:
        return f"{val / 1024:.2f} GB"
    return f"{val:.0f} MB" if val >= 10 else f"{val:.1f} MB"


def format_short_date(recorded_at: str = "", finished_at: str = "") -> str:
    for raw in (recorded_at, finished_at):
        text = str(raw or "").strip()
        if not text:
            continue
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            return dt.strftime("%d.%m.%Y")
        except ValueError:
            pass
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            parts = text[:10].split("-")
            if len(parts) == 3:
                return f"{parts[2]}.{parts[1]}.{parts[0]}"
    return ""


def _truncate(text: str, max_len: int = 70) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


def build_vod_link(
    channel_username: str,
    forum_chat_id: str,
    topic_id: int,
    message_id: int,
) -> str:
    return f"{build_topic_link(channel_username, forum_chat_id, int(topic_id))}/{int(message_id)}"


def render_topic_index_html(
    topic_name: str,
    entries: list[dict[str, Any]],
    total_count: int,
    channel_username: str,
    forum_chat_id: str,
    topic_id: int,
    updated_at: datetime | None = None,
) -> str:
    """Rendert die angepinnte Topic-Uebersicht als Telegram-HTML (<= 4096 Zeichen)."""
    ts = updated_at or datetime.now(timezone.utc)
    display_topic = escape_html(_truncate(topic_name or f"Topic {topic_id}", 64))
    lines: list[str] = []

    for idx, entry in enumerate(entries, start=1):
        msg_id = entry.get("message_id")
        if not isinstance(msg_id, int):
            continue
        title = escape_html(_truncate(entry.get("title") or "VOD", 72))
        url = build_vod_link(channel_username, forum_chat_id, topic_id, msg_id)
        meta_parts: list[str] = []
        duration = str(entry.get("duration") or "").strip()
        if duration and duration.upper() != "N/A":
            meta_parts.append(escape_html(duration))
        size_str = format_size_mb(entry.get("size_mb"))
        if size_str:
            meta_parts.append(size_str)
        mids = entry.get("message_ids") or []
        if isinstance(mids, list) and len(mids) > 1:
            meta_parts.append(f"{len(mids)} Teile")
        short_date = format_short_date(entry.get("recorded_at", ""), entry.get("finished_at", ""))
        if short_date:
            meta_parts.append(short_date)
        suffix = f" · {' · '.join(meta_parts)}" if meta_parts else ""
        lines.append(f'{idx}. <a href="{url}">{title}</a>{suffix}')

    footer = f"\n\n🕒 <i>Aktualisiert: {ts.strftime('%d.%m.%Y %H:%M')} UTC</i>"

    if not lines:
        return f"📑 <b>VOD-Übersicht</b> — <i>{display_topic}</i>\n\nNoch keine VODs indexiert.{footer}"

    while lines:
        shown = len(lines)
        total = max(total_count, shown)
        subline = (
            f"<i>Letzte {shown} von {total} archivierten VODs</i>"
            if total > shown
            else f"<i>{total} archivierte(s) VOD(s)</i>"
        )
        header = f"📑 <b>VOD-Übersicht</b> — <i>{display_topic}</i>\n{subline}\n\n"
        text = header + "\n".join(lines) + footer
        if len(text) <= TELEGRAM_MAX_MESSAGE_LEN:
            return text
        lines.pop()

    return f"📑 <b>VOD-Übersicht</b> — <i>{display_topic}</i>{footer}"


def _read_jsonl_vods(path: str) -> list[dict[str, Any]]:
    if not path or not os.path.exists(path):
        return []
    dedup: dict[tuple[int, int], dict[str, Any]] = {}
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            for raw in fh:
                raw = raw.strip()
                if not raw:
                    continue
                try:
                    item = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                tid = item.get("topic_id")
                mid = item.get("message_id")
                if not mid:
                    mids = item.get("message_ids") or item.get("forum_message_ids") or []
                    mid = mids[0] if mids else None
                if isinstance(tid, int) and isinstance(mid, int):
                    item["topic_id"] = tid
                    item["message_id"] = mid
                    dedup[(tid, mid)] = item
    except OSError as exc:
        logger.warning("Konnte VOD-Index %s nicht lesen: %s", path, exc)
    return list(dedup.values())


def _write_json_atomic(path: str, data: dict[str, Any]) -> None:
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    tmp_path = f"{path}.tmp"
    with open(tmp_path, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2, ensure_ascii=False)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp_path, path)


class TopicIndexManager:
    """Verwaltet eine angepinnte Uebersichtsnachricht pro Forum-Topic."""

    def __init__(
        self,
        state_dir: str,
        channel_username: str = "",
        vod_index_file: str | None = None,
        db: Any = None,
        enabled: bool = False,
        limit: int = DEFAULT_TOPIC_INDEX_LIMIT,
    ) -> None:
        self.state_dir = state_dir
        self.channel_username = (channel_username or "").strip().lstrip("@")
        self.vod_index_file = vod_index_file or os.path.join(state_dir, "vod_index.jsonl")
        self.pins_file = os.path.join(state_dir, "topic_index_messages.json")
        self.db = db
        self.enabled = bool(enabled)
        self.limit = max(1, min(50, int(limit)))
        self._io_lock = threading.Lock()
        self._topic_locks: dict[tuple[str, int], asyncio.Lock] = {}

    def _get_lock(self, forum_chat_id: str, topic_id: int) -> asyncio.Lock:
        key = (str(forum_chat_id), int(topic_id))
        lock = self._topic_locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._topic_locks[key] = lock
        return lock

    def _load_pins_json(self) -> dict[str, int]:
        try:
            with open(self.pins_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def get_pinned_message_id(self, forum_chat_id: str, topic_id: int) -> int | None:
        if self.db is not None:
            return self.db.get_topic_index_message_id(str(forum_chat_id), int(topic_id))
        key = f"{forum_chat_id}:{int(topic_id)}"
        raw = self._load_pins_json().get(key)
        return int(raw) if isinstance(raw, int) and not isinstance(raw, bool) and raw > 0 else None

    def set_pinned_message_id(self, forum_chat_id: str, topic_id: int, message_id: int) -> None:
        if self.db is not None:
            self.db.set_topic_index_message_id(str(forum_chat_id), int(topic_id), int(message_id))
            return
        with self._io_lock:
            pins = self._load_pins_json()
            pins[f"{forum_chat_id}:{int(topic_id)}"] = int(message_id)
            _write_json_atomic(self.pins_file, pins)

    def delete_pinned_message_id(self, forum_chat_id: str, topic_id: int) -> None:
        if self.db is not None:
            self.db.delete_topic_index_message_id(str(forum_chat_id), int(topic_id))
            return
        with self._io_lock:
            pins = self._load_pins_json()
            if pins.pop(f"{forum_chat_id}:{int(topic_id)}", None) is not None:
                _write_json_atomic(self.pins_file, pins)

    def get_recent_vods(self, forum_chat_id: str, topic_id: int) -> tuple[list[dict[str, Any]], int]:
        if self.db is not None:
            return self.db.query_recent_vods(
                topic_id=int(topic_id),
                limit=self.limit,
                forum_chat_id=str(forum_chat_id),
            )
        chat_filter = str(forum_chat_id or "").strip()
        all_items = _read_jsonl_vods(self.vod_index_file)
        filtered = [
            item
            for item in all_items
            if item.get("topic_id") == int(topic_id)
            and (
                not chat_filter
                or not str(item.get("forum_chat_id") or "").strip()
                or str(item.get("forum_chat_id")).strip() == chat_filter
            )
        ]
        filtered.sort(
            key=lambda x: (str(x.get("finished_at") or ""), int(x.get("message_id") or 0)),
            reverse=True,
        )
        return filtered[: self.limit], len(filtered)

    async def refresh_topic(
        self,
        client: Any,
        forum_chat_id: int | str,
        topic_id: int,
        topic_name: str | None = None,
    ) -> dict[str, Any]:
        """Erstellt oder aktualisiert die angepinnte Uebersicht eines Topics."""
        if client is None:
            return {"status": "skipped", "reason": "no_client"}
        chat_key = str(forum_chat_id).strip()
        tid = int(topic_id)

        async with self._get_lock(chat_key, tid):
            entries, total_count = await asyncio.to_thread(self.get_recent_vods, chat_key, tid)
            if not entries:
                return {"status": "skipped", "reason": "no_vods", "topic_id": tid}

            resolved_name = (
                str(topic_name or "").strip()
                or str(entries[0].get("topic_name") or "").strip()
                or str(entries[0].get("streamer") or "").strip()
                or f"Topic {tid}"
            )
            html_text = render_topic_index_html(
                topic_name=resolved_name,
                entries=entries,
                total_count=total_count,
                channel_username=self.channel_username,
                forum_chat_id=chat_key,
                topic_id=tid,
            )

            peer = _coerce_chat_ref(chat_key)
            existing_msg_id = await asyncio.to_thread(self.get_pinned_message_id, chat_key, tid)

            if existing_msg_id:
                try:
                    await client.edit_message(
                        peer,
                        existing_msg_id,
                        html_text,
                        parse_mode="html",
                        link_preview=False,
                    )
                    logger.info(
                        "Topic-Uebersicht aktualisiert (Topic %d, Msg %d, %d/%d VODs).",
                        tid,
                        existing_msg_id,
                        len(entries),
                        total_count,
                    )
                    return {
                        "status": "updated",
                        "topic_id": tid,
                        "message_id": existing_msg_id,
                        "entries": len(entries),
                        "total": total_count,
                    }
                except Exception as exc:
                    if _is_not_modified_error(exc):
                        return {
                            "status": "unchanged",
                            "topic_id": tid,
                            "message_id": existing_msg_id,
                        }
                    if _is_missing_message_error(exc):
                        logger.info(
                            "Alte Topic-Uebersicht (Topic %d, Msg %d) nicht mehr vorhanden, erstelle neu.",
                            tid,
                            existing_msg_id,
                        )
                        await asyncio.to_thread(self.delete_pinned_message_id, chat_key, tid)
                    else:
                        logger.warning(
                            "Konnte Topic-Uebersicht (Topic %d, Msg %d) nicht bearbeiten: %s",
                            tid,
                            existing_msg_id,
                            exc,
                        )
                        return {"status": "error", "topic_id": tid, "error": str(exc)}

            sent = await client.send_message(
                peer,
                html_text,
                parse_mode="html",
                link_preview=False,
                reply_to=tid,
            )
            new_msg_id = int(sent.id)
            pinned = False
            try:
                await client.pin_message(peer, new_msg_id, notify=False)
                pinned = True
            except Exception as pin_err:
                if _is_pin_permission_error(pin_err):
                    logger.warning(
                        "Fehlende Pin-Berechtigung fuer Topic %d (Msg %d wurde trotzdem gespeichert): %s",
                        tid,
                        new_msg_id,
                        pin_err,
                    )
                else:
                    logger.warning(
                        "Konnte Topic-Uebersicht (Topic %d, Msg %d) nicht anpinnen: %s",
                        tid,
                        new_msg_id,
                        pin_err,
                    )

            await asyncio.to_thread(self.set_pinned_message_id, chat_key, tid, new_msg_id)
            logger.info(
                "Topic-Uebersicht erstellt (Topic %d, Msg %d, pinned=%s, %d/%d VODs).",
                tid,
                new_msg_id,
                pinned,
                len(entries),
                total_count,
            )
            return {
                "status": "created",
                "topic_id": tid,
                "message_id": new_msg_id,
                "pinned": pinned,
                "entries": len(entries),
                "total": total_count,
            }

    async def refresh_all_topics(
        self,
        client: Any,
        forum_chat_id: int | str,
        topic_names: dict[int, str],
    ) -> dict[str, Any]:
        summary = {"updated": 0, "created": 0, "unchanged": 0, "skipped": 0, "errors": 0, "topics": []}
        for tid in sorted(topic_names):
            try:
                res = await self.refresh_topic(
                    client=client,
                    forum_chat_id=forum_chat_id,
                    topic_id=tid,
                    topic_name=topic_names[tid],
                )
            except Exception as exc:
                res = {"status": "error", "topic_id": tid, "error": str(exc)}
            st = res.get("status", "errors")
            if st in summary:
                summary[st] += 1
            else:
                summary["errors"] += 1
            summary["topics"].append(res)
        return summary

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "limit": self.limit,
        }


# ------------------------------------------------------------------ Digest


def normalize_digest_interval(raw: str) -> str:
    val = str(raw or "daily").strip().lower()
    if val in ("weekly", "week", "w", "7d", "woche"):
        return "weekly"
    return "daily"


def next_digest_run_after(
    now_dt: datetime,
    interval: str = "daily",
    hour_utc: int = 8,
    weekday: int = 0,
) -> datetime:
    """Berechnet den naechsten Digest-Zeitpunkt in UTC strikt nach `now_dt`."""
    if now_dt.tzinfo is None:
        now_dt = now_dt.replace(tzinfo=timezone.utc)
    else:
        now_dt = now_dt.astimezone(timezone.utc)
    hour = max(0, min(23, int(hour_utc)))
    norm_interval = normalize_digest_interval(interval)
    candidate = now_dt.replace(hour=hour, minute=0, second=0, microsecond=0)

    if norm_interval == "weekly":
        target_wd = max(0, min(6, int(weekday)))
        days_ahead = (target_wd - now_dt.weekday()) % 7
        candidate = candidate + timedelta(days=days_ahead)
        if candidate <= now_dt:
            candidate += timedelta(days=7)
        return candidate

    if candidate <= now_dt:
        candidate += timedelta(days=1)
    return candidate


def get_disk_usage_info(
    path: str,
    *,
    min_free_gb: float | None = None,
) -> dict[str, Any] | None:
    target = path if path and os.path.exists(path) else os.getcwd()
    try:
        usage = shutil.disk_usage(target)
    except OSError:
        return None
    total = float(usage.total or 0)
    free = float(usage.free or 0)
    free_pct = (free / total * 100.0) if total > 0 else 0.0
    used_pct = 100.0 - free_pct if total > 0 else 0.0
    min_bytes = (
        max(0.0, float(min_free_gb)) * (1024 ** 3)
        if min_free_gb is not None
        else float(LOW_DISK_FREE_BYTES)
    )
    return {
        "path": target,
        "free_bytes": int(free),
        "total_bytes": int(total),
        "free_gb": round(free / (1024 ** 3), 1),
        "total_gb": round(total / (1024 ** 3), 1),
        "free_pct": round(free_pct, 1),
        "used_pct": round(used_pct, 1),
        "min_free_gb": round(min_bytes / (1024 ** 3), 1),
        "low": free < min_bytes or free_pct < LOW_DISK_FREE_PCT,
    }


def check_disk_space(
    path: str,
    *,
    expected_bytes: int = 0,
    min_free_gb: float = 5.0,
    size_factor: float = 2.0,
    stage: str = "download",
) -> dict[str, Any]:
    """Prueft, ob vor Download oder Split genug freier Speicherplatz vorhanden ist.

    - ``download``: erwartet mindestens ``min_free_gb + expected_bytes * size_factor``
      (weil Download + moegliches Split-Segment temporaer parallel liegen).
    - ``split``: die Originaldatei liegt bereits auf Platte, daher wird mindestens
      ``min_free_gb + expected_bytes * max(1.0, size_factor - 0.5)`` verlangt.
    """
    info = get_disk_usage_info(path, min_free_gb=min_free_gb)
    if info is None:
        return {"ok": True, "unknown": True, "reason": "disk_usage unavailable", "stage": stage}

    min_bytes = int(max(0.0, float(min_free_gb)) * (1024 ** 3))
    exp = max(0, int(expected_bytes or 0))
    factor = max(1.0, float(size_factor or 1.0))
    effective_factor = factor if stage == "download" else max(1.0, factor - 0.5)
    required_bytes = min_bytes + int(exp * effective_factor)
    free_bytes = int(info["free_bytes"])
    ok = free_bytes >= required_bytes
    return {
        **info,
        "ok": ok,
        "stage": stage,
        "expected_bytes": exp,
        "factor": round(effective_factor, 2),
        "required_bytes": required_bytes,
        "required_gb": round(required_bytes / (1024 ** 3), 2),
        "shortfall_gb": round(max(0, required_bytes - free_bytes) / (1024 ** 3), 2),
    }


def _query_vod_stats_from_jsonl(vod_index_file: str, since_iso: str) -> dict[str, Any]:
    entries = _read_jsonl_vods(vod_index_file)
    total_all = len(entries)
    count = 0
    total_mb = 0.0
    by_topic: dict[str, dict[str, Any]] = {}
    for item in entries:
        finished = str(item.get("finished_at") or "")
        if finished < since_iso:
            continue
        count += 1
        try:
            sz = float(item.get("size_mb") or 0.0)
        except (TypeError, ValueError):
            sz = 0.0
        total_mb += sz
        label = str(item.get("topic_name") or item.get("streamer") or "Unbekannt")
        bucket = by_topic.setdefault(label, {"label": label, "count": 0, "size_mb": 0.0})
        bucket["count"] += 1
        bucket["size_mb"] += sz

    top_topics = sorted(
        by_topic.values(),
        key=lambda b: (b["count"], b["size_mb"]),
        reverse=True,
    )[:5]
    return {
        "count": count,
        "total_size_mb": total_mb,
        "total_all": total_all,
        "top_topics": top_topics,
    }


def _format_cookie_age(path: str, now_ts: float) -> str:
    try:
        age_sec = max(0.0, now_ts - os.path.getmtime(path))
    except OSError:
        return "unbekannt"
    if age_sec < 3600:
        return f"{int(age_sec // 60)}m alt"
    if age_sec < 86400:
        return f"{int(age_sec // 3600)}h alt"
    return f"{int(age_sec // 86400)}d alt"


def build_digest_html(
    *,
    interval: str,
    vod_stats: dict[str, Any],
    job_stats: dict[str, int],
    rss_status: dict[str, Any] | None,
    sr_status: dict[str, Any] | None,
    disk_info: dict[str, Any] | None,
    sr_cookie_files: dict[str, str] | None = None,
    cookies_dir: str = "",
    now_dt: datetime | None = None,
) -> str:
    """Erstellt den kompakten HTML-Digest fuer Telegram."""
    now = now_dt or datetime.now(timezone.utc)
    norm_interval = normalize_digest_interval(interval)
    title = "Wochen-Digest (letzte 7 Tage)" if norm_interval == "weekly" else "Tages-Digest (letzte 24h)"

    count = int(vod_stats.get("count") or 0)
    total_size_mb = float(vod_stats.get("total_size_mb") or 0.0)
    total_all = int(vod_stats.get("total_all") or 0)
    size_label = format_size_mb(total_size_mb) or "0 MB"

    lines: list[str] = [
        f"📊 <b>{title}</b>",
        f"<i>Stand: {now.strftime('%d.%m.%Y %H:%M')} UTC</i>",
        "",
        f"🎬 <b>Archiviert:</b> {count} VOD(s) · {size_label} <i>(Gesamt im Index: {total_all})</i>",
    ]

    top_topics = vod_stats.get("top_topics") or []
    if top_topics:
        top_parts = [
            f"{escape_html(_truncate(t['label'], 24))} ({int(t['count'])})"
            for t in top_topics[:5]
        ]
        lines.append(f"   Top: {', '.join(top_parts)}")

    # Fehler / Retries
    q_queued = int(job_stats.get("queued") or 0)
    q_failed = int(job_stats.get("failed") or 0)
    q_retried = int(job_stats.get("retried") or 0)
    err_lines: list[str] = []
    if q_queued or q_failed or q_retried:
        err_lines.append(f"Queue: {q_queued} offen · {q_failed} Fehler · {q_retried} Retries")
    else:
        err_lines.append("Queue: 0 offen · 0 Fehler")

    if rss_status and rss_status.get("enabled"):
        rc = rss_status.get("counts") or {}
        err_lines.append(
            f"RSS: {int(rc.get('retry') or 0)} Retry · {int(rc.get('failed') or 0)} Fehler"
            f" · {int(rc.get('live') or 0)} Live · {int(rc.get('challenge') or 0)} Captcha"
        )
    if sr_status and sr_status.get("enabled"):
        sr_errs = int((sr_status.get("totals") or {}).get("errors") or 0)
        mode_tag = " (Shadow)" if sr_status.get("shadow_mode") else ""
        err_lines.append(f"Streamrecorder{mode_tag}: {sr_errs} Fehler gesamt")

    lines.append("")
    lines.append("⚠️ <b>Fehler & Retries:</b>")
    for item in err_lines:
        lines.append(f"   • {escape_html(item)}")

    # Speicherplatz
    lines.append("")
    if disk_info:
        disk_icon = "🔴" if disk_info["low"] else "💾"
        lines.append(
            f"{disk_icon} <b>Speicher:</b> {disk_info['free_gb']} GB frei "
            f"von {disk_info['total_gb']} GB ({disk_info['free_pct']}%)"
        )
    else:
        lines.append("💾 <b>Speicher:</b> nicht ermittelbar")

    # Cookie-Status
    lines.append("")
    lines.append("🍪 <b>Cookie-Status:</b>")
    now_ts = now.timestamp()
    if sr_status and sr_status.get("enabled"):
        for acc in sr_status.get("accounts") or []:
            acc_name = escape_html(str(acc.get("account") or "?"))
            ok = acc.get("ok")
            if ok is True:
                lines.append(f"   • SR <code>{acc_name}</code>: ✅ OK")
            elif ok is False:
                err_short = escape_html(_truncate(acc.get("error") or "Fehler", 60))
                lines.append(f"   • SR <code>{acc_name}</code>: ❌ {err_short}")
            else:
                lines.append(f"   • SR <code>{acc_name}</code>: ⏳ noch nicht geprüft")
    elif sr_cookie_files and cookies_dir:
        for acc_name, filename in sr_cookie_files.items():
            full_path = os.path.join(cookies_dir, filename)
            if os.path.exists(full_path):
                age = _format_cookie_age(full_path, now_ts)
                lines.append(f"   • SR <code>{escape_html(acc_name)}</code>: 📄 vorhanden ({age})")
            else:
                lines.append(f"   • SR <code>{escape_html(acc_name)}</code>: ❌ Datei fehlt")

    notube = (rss_status or {}).get("notube") or {}
    if notube:
        if notube.get("last_error"):
            err_short = escape_html(_truncate(notube["last_error"], 60))
            lines.append(f"   • notube: ❌ {err_short}")
        elif notube.get("authenticated"):
            plus_tag = " (Plus)" if notube.get("plus") else ""
            lines.append(f"   • notube: ✅ eingeloggt{plus_tag}")
        elif notube.get("cookies_exists") or notube.get("cookie_configured"):
            c_path = notube.get("cookies_file") or ""
            age = f" ({_format_cookie_age(c_path, now_ts)})" if c_path and os.path.exists(c_path) else ""
            lines.append(f"   • notube: 📄 Cookie vorhanden{age}")
        else:
            lines.append("   • notube: ❌ kein Cookie")

    text = "\n".join(lines)
    if len(text) > TELEGRAM_MAX_MESSAGE_LEN:
        text = text[: TELEGRAM_MAX_MESSAGE_LEN - 1] + "…"
    return text


class DigestScheduler:
    """Sendet optional einen kompakten Tages- oder Wochen-Digest per Telegram."""

    def __init__(
        self,
        *,
        state_dir: str,
        vod_index_file: str | None = None,
        db: Any = None,
        enabled: bool = False,
        interval: str = "daily",
        hour_utc: int = 8,
        weekday: int = 0,
        get_client: Callable[[], Any] | None = None,
        get_targets: Callable[[], list[str]] | None = None,
        get_job_stats: Callable[[], dict[str, int]] | None = None,
        get_rss_status: Callable[[], dict[str, Any]] | None = None,
        get_sr_status: Callable[[], dict[str, Any]] | None = None,
        sr_cookie_files: dict[str, str] | None = None,
        cookies_dir: str = "",
    ) -> None:
        self.state_dir = state_dir
        self.vod_index_file = vod_index_file or os.path.join(state_dir, "vod_index.jsonl")
        self.meta_file = os.path.join(state_dir, "digest_state.json")
        self.db = db
        self.enabled = bool(enabled)
        self.interval = normalize_digest_interval(interval)
        self.hour_utc = max(0, min(23, int(hour_utc)))
        self.weekday = max(0, min(6, int(weekday)))
        self.get_client = get_client
        self.get_targets = get_targets
        self.get_job_stats = get_job_stats
        self.get_rss_status = get_rss_status
        self.get_sr_status = get_sr_status
        self.sr_cookie_files = dict(sr_cookie_files or {})
        self.cookies_dir = cookies_dir

        self._task: asyncio.Task | None = None
        self._stopping = False
        self._last_sent_at: float | None = self._load_last_sent()
        self._last_error: str | None = None

    def _load_last_sent(self) -> float | None:
        if self.db is not None:
            raw = self.db.get_meta("digest_last_sent_at")
            if raw:
                try:
                    return float(raw)
                except ValueError:
                    return None
            return None
        try:
            with open(self.meta_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            raw = data.get("last_sent_at")
            return float(raw) if raw is not None else None
        except (FileNotFoundError, json.JSONDecodeError, OSError, TypeError, ValueError):
            return None

    def _save_last_sent(self, ts: float) -> None:
        self._last_sent_at = float(ts)
        if self.db is not None:
            self.db.set_meta("digest_last_sent_at", str(float(ts)))
            return
        try:
            _write_json_atomic(self.meta_file, {"last_sent_at": float(ts)})
        except OSError as exc:
            logger.warning("Konnte Digest-State nicht speichern: %s", exc)

    def _window_seconds(self) -> int:
        return 7 * 86400 if self.interval == "weekly" else 86400

    def build_digest(self, now_dt: datetime | None = None) -> str:
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        since_dt = now - timedelta(seconds=self._window_seconds())
        since_iso = since_dt.isoformat(timespec="seconds")

        if self.db is not None:
            vod_stats = self.db.query_vod_stats_since(since_iso)
        else:
            vod_stats = _query_vod_stats_from_jsonl(self.vod_index_file, since_iso)

        job_stats = self.get_job_stats() if self.get_job_stats else {}
        rss_status = self.get_rss_status() if self.get_rss_status else None
        sr_status = self.get_sr_status() if self.get_sr_status else None
        disk_info = get_disk_usage_info(self.state_dir)

        return build_digest_html(
            interval=self.interval,
            vod_stats=vod_stats,
            job_stats=job_stats,
            rss_status=rss_status,
            sr_status=sr_status,
            disk_info=disk_info,
            sr_cookie_files=self.sr_cookie_files,
            cookies_dir=self.cookies_dir,
            now_dt=now,
        )

    async def send_digest(
        self,
        client: Any = None,
        targets: list[str] | None = None,
        dry_run: bool = False,
        now_dt: datetime | None = None,
    ) -> dict[str, Any]:
        now = (now_dt or datetime.now(timezone.utc)).astimezone(timezone.utc)
        message = await asyncio.to_thread(self.build_digest, now)
        if dry_run:
            return {"status": "preview", "interval": self.interval, "message": message}

        tg_client = client if client is not None else (self.get_client() if self.get_client else None)
        if tg_client is None:
            self._last_error = "Kein aktiver Telegram-Client verfuegbar."
            return {"status": "error", "error": self._last_error}

        dests = targets if targets is not None else (self.get_targets() if self.get_targets else [])
        dests = [str(d).strip() for d in dests if str(d).strip()]
        if not dests:
            self._last_error = "Keine Digest-Empfaenger konfiguriert."
            return {"status": "error", "error": self._last_error}

        sent = 0
        errors: list[str] = []
        for dest in dests:
            try:
                await tg_client.send_message(_coerce_chat_ref(dest), message, parse_mode="html", link_preview=False)
                sent += 1
            except Exception as exc:
                errors.append(f"{dest}: {exc}")
                logger.warning("Konnte Digest nicht an '%s' senden: %s", dest, exc)

        if sent > 0:
            await asyncio.to_thread(self._save_last_sent, now.timestamp())
            self._last_error = "; ".join(errors) if errors else None
            logger.info("Telegram-%s-Digest an %d Empfaenger gesendet.", self.interval, sent)
            return {
                "status": "sent",
                "interval": self.interval,
                "sent": sent,
                "errors": errors,
            }

        self._last_error = "; ".join(errors) if errors else "Versand fehlgeschlagen."
        return {"status": "error", "error": self._last_error}

    def start(self) -> None:
        if not self.enabled:
            return
        self._stopping = False
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        self._stopping = True
        if self._task and not self._task.done():
            self._task.cancel()

    async def _loop(self) -> None:
        try:
            while not self._stopping:
                now_dt = datetime.now(timezone.utc)
                next_run = next_digest_run_after(
                    now_dt,
                    interval=self.interval,
                    hour_utc=self.hour_utc,
                    weekday=self.weekday,
                )
                wait_seconds = max(1.0, (next_run - now_dt).total_seconds())
                # In Stuecken schlafen, damit Shutdown/Uhrenaenderungen sauber greifen.
                while not self._stopping and wait_seconds > 0:
                    chunk = min(wait_seconds, 3600.0)
                    await asyncio.sleep(chunk)
                    now_dt = datetime.now(timezone.utc)
                    wait_seconds = (next_run - now_dt).total_seconds()
                if self._stopping:
                    break
                try:
                    await self.send_digest()
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._last_error = str(exc)
                    logger.error("Geplanter Digest-Versand fehlgeschlagen: %s", exc, exc_info=True)
        except asyncio.CancelledError:
            logger.info("Digest-Scheduler gestoppt.")

    def status(self) -> dict[str, Any]:
        next_run = (
            next_digest_run_after(
                datetime.now(timezone.utc),
                interval=self.interval,
                hour_utc=self.hour_utc,
                weekday=self.weekday,
            ).isoformat(timespec="seconds")
            if self.enabled
            else None
        )
        return {
            "enabled": self.enabled,
            "interval": self.interval,
            "hour_utc": self.hour_utc,
            "weekday": self.weekday,
            "last_sent_at": self._last_sent_at,
            "next_run_at": next_run,
            "last_error": self._last_error,
        }

    def summary(self) -> dict[str, Any]:
        return {
            "enabled": self.enabled,
            "interval": self.interval,
            "last_sent_at": self._last_sent_at,
            "last_error": self._last_error,
        }
