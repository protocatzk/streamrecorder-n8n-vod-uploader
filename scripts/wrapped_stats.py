#!/usr/bin/env python3
"""Read-only RippersArchiv Bot Wrapped Statistik- & Full-HD-Grafik-Generator.

Liest Produktionsdaten ausschliesslich lesend aus:
  1. der oeffentlichen Read-Only-API von `topic-search` (Standard, nur HTTP GET), oder
  2. direkt aus einer lokalen `state.db` im strikten SQLite Read-Only-Modus (`?mode=ro`).

Erzeugt daraus eine 1920x1080 (Full-HD) Wrapped-Grafik als PNG (via Headless-Chromium)
sowie optional das eigenstaendige HTML und die aggregierten JSON-Kennzahlen.

Beispiele:
  python3 scripts/wrapped_stats.py --year 2026 -o wrapped_2026.png
  python3 scripts/wrapped_stats.py --db vod-uploader/state_data/state.db --year 2026 -o wrapped_2026.png
  python3 scripts/wrapped_stats.py --year all --date-mode recorded -o wrapped_all.png
"""

from __future__ import annotations

import argparse
import collections
import csv
import glob
import html
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_API_URL = "https://search.positronium.dev/search"
USER_AGENT = "RippersArchiv-Wrapped-Generator/1.0 (read-only)"

_MONTH_SHORT_DE = {
    "01": "Jan",
    "02": "Feb",
    "03": "Mär",
    "04": "Apr",
    "05": "Mai",
    "06": "Jun",
    "07": "Jul",
    "08": "Aug",
    "09": "Sep",
    "10": "Okt",
    "11": "Nov",
    "12": "Dez",
}

_MONTH_FULL_DE = {
    "01": "Januar",
    "02": "Februar",
    "03": "März",
    "04": "April",
    "05": "Mai",
    "06": "Juni",
    "07": "Juli",
    "08": "August",
    "09": "September",
    "10": "Oktober",
    "11": "November",
    "12": "Dezember",
}

_WEEKDAY_DE = ["Mo", "Di", "Mi", "Do", "Fr", "Sa", "So"]

_PLATFORM_META: dict[str, tuple[str, str]] = {
    "tiktok": ("TikTok", "#22d3ee"),
    "twitch": ("Twitch", "#a855f7"),
    "youtube": ("YouTube", "#f43f5e"),
    "x": ("X / Twitter", "#60a5fa"),
    "kick": ("Kick", "#10b981"),
    "instagram": ("Instagram", "#f59e0b"),
    "rumble": ("Rumble", "#84cc16"),
    "unbekannt": ("Sonstige", "#64748b"),
}


# ------------------------------------------------------------------ Helpers


def unescape_csv_cell(value: Any) -> str:
    """Macht das Excel-Formel-Escaping (`_csv_safe`) aus topic-search rueckgaengig."""
    text = str(value if value is not None else "").strip()
    if len(text) >= 2 and text[0] == "'" and text[1] in ("=", "+", "-", "@", "\t", "\r"):
        return text[1:]
    return text


def normalize_key(text: str) -> str:
    value = str(text or "")
    key = re.sub(r"[^a-zA-Z0-9]", "", value)
    return (key or "".join(c for c in value if c.isalnum())).lower()


def parse_duration_sec(raw: Any) -> float:
    if raw is None or raw == "" or str(raw).strip().upper() == "N/A":
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else 0.0
    text = str(raw).strip()
    if text.isdigit():
        return float(text)
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return 0.0
        if len(nums) == 3:
            return nums[0] * 3600.0 + nums[1] * 60.0 + nums[2]
        if len(nums) == 2:
            return nums[0] * 60.0 + nums[1]
    return 0.0


def _iso_to_date_str(value: Any) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return date.fromisoformat(text[:10]).isoformat()
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except ValueError:
        return ""


def _pick_display_name(aliases: list[str]) -> str:
    def score(alias: str) -> int:
        points = 0
        if not alias.startswith("@"):
            points += 2
        if not alias.startswith("_"):
            points += 1
        if not alias.isdigit():
            points += 2
        if " " in alias:
            points += 1
        if any(ch.isupper() for ch in alias):
            points += 1
        if "." in alias:
            points -= 1
        return points

    return sorted(aliases, key=lambda a: (-score(a), len(a), a.lower()))[0]


def fmt_int_de(value: int | float) -> str:
    return f"{int(round(value)):,}".replace(",", ".")


def fmt_dec_de(value: float, decimals: int = 1) -> str:
    formatted = f"{value:,.{decimals}f}"
    return formatted.replace(",", "_").replace(".", ",").replace("_", ".")


def fmt_volume_gb(gb: float, decimals_tb: int = 2, decimals_gb: int = 1) -> str:
    if gb >= 1024.0:
        return f"{fmt_dec_de(gb / 1024.0, decimals_tb)} TB"
    if gb >= 100.0:
        return f"{fmt_int_de(gb)} GB"
    return f"{fmt_dec_de(gb, decimals_gb)} GB"


def fmt_date_de(iso_day: str) -> str:
    if not iso_day or len(iso_day) < 10:
        return "–"
    try:
        dt = date.fromisoformat(iso_day[:10])
        return dt.strftime("%d.%m.%Y")
    except ValueError:
        return iso_day


def fmt_duration_hm(seconds: float) -> str:
    total_min = int(round(max(0.0, seconds) / 60.0))
    hours, mins = divmod(total_min, 60)
    if hours > 0:
        return f"{hours}h {mins:02d}m"
    return f"{mins}m"


def _truncate(text: str, max_len: int = 22) -> str:
    clean = " ".join(str(text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[: max_len - 1].rstrip() + "…"


# ----------------------------------------------------------- Read-Only Fetchers


def _http_get_bytes(url: str, timeout: float = 25.0, retries: int = 3) -> bytes:
    last_exc: Exception | None = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            url,
            method="GET",
            headers={
                "User-Agent": USER_AGENT,
                "Accept": "application/json, text/csv;q=0.9, */*;q=0.5",
            },
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                return resp.read()
        except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError) as exc:
            last_exc = exc
            if attempt < retries:
                time.sleep(0.8 * attempt)
    raise RuntimeError(f"GET {url} fehlgeschlagen: {last_exc}") from last_exc


def load_records_from_api(
    api_url: str,
    *,
    year: str = "2026",
    date_mode: str = "uploaded",
    delay: float = 0.15,
    verbose: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Liest VOD-Eintraege strikt lesend per GET ueber die oeffentliche topic-search-API."""
    base = api_url.rstrip("/")
    dm = "recorded" if date_mode == "recorded" else "uploaded"
    stats_url = f"{base}/api/stats?{urllib.parse.urlencode({'date_mode': dm})}"
    if verbose:
        print(f"[API] Lese Uebersicht (GET): {stats_url}", file=sys.stderr)
    stats_payload = json.loads(_http_get_bytes(stats_url).decode("utf-8"))

    months_available = [str(m.get("key") or "") for m in (stats_payload.get("months") or []) if m.get("key")]
    if year.lower() == "all":
        target_months = months_available
    else:
        prefix = f"{year}-"
        target_months = [m for m in months_available if m.startswith(prefix)]

    records: list[dict[str, Any]] = []
    for idx, month_key in enumerate(target_months):
        qs = urllib.parse.urlencode({"format": "csv", "date_mode": dm, "month": month_key})
        export_url = f"{base}/api/export?{qs}"
        if verbose:
            print(f"[API] Lese Monat {month_key} ({idx + 1}/{len(target_months)})...", file=sys.stderr)
        raw_csv = _http_get_bytes(export_url).decode("utf-8-sig", errors="replace")
        reader = csv.DictReader(io.StringIO(raw_csv))
        for row in reader:
            size_raw = unescape_csv_cell(row.get("size_mb"))
            try:
                size_mb = float(size_raw) if size_raw else 0.0
            except ValueError:
                size_mb = 0.0
            try:
                topic_id = int(unescape_csv_cell(row.get("topic_id")) or 0)
            except ValueError:
                topic_id = 0
            try:
                parts = max(1, int(unescape_csv_cell(row.get("parts")) or 1))
            except ValueError:
                parts = 1
            try:
                message_id = int(unescape_csv_cell(row.get("message_id")) or 0)
            except ValueError:
                message_id = 0

            records.append(
                {
                    "date_recorded": _iso_to_date_str(unescape_csv_cell(row.get("date_recorded"))),
                    "date_uploaded": _iso_to_date_str(unescape_csv_cell(row.get("date_uploaded"))),
                    "streamer": unescape_csv_cell(row.get("streamer")),
                    "topic_name": unescape_csv_cell(row.get("topic_name")),
                    "topic_id": topic_id,
                    "title": unescape_csv_cell(row.get("title")) or "VOD",
                    "platform": unescape_csv_cell(row.get("platform")).lower(),
                    "source": unescape_csv_cell(row.get("source")).lower(),
                    "duration": unescape_csv_cell(row.get("duration")),
                    "size_mb": size_mb,
                    "parts": parts,
                    "message_id": message_id,
                }
            )
        if delay > 0 and idx + 1 < len(target_months):
            time.sleep(delay)

    meta = {
        "source_type": "api",
        "source_label": urllib.parse.urlparse(base).netloc or base,
        "rev": str(stats_payload.get("rev") or ""),
        "archive_all_time_vods": int((stats_payload.get("archive") or {}).get("total_vods") or len(records)),
        "archive_all_time_topics": int((stats_payload.get("archive") or {}).get("total_topics") or 0),
    }
    return records, meta


def load_records_from_sqlite(
    db_path: Path,
    *,
    year: str = "2026",
    date_mode: str = "uploaded",
    verbose: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Liest `vod_index` strikt lesend direkt aus `state.db` (`?mode=ro` + `PRAGMA query_only`)."""
    abs_path = db_path.resolve()
    if not abs_path.is_file():
        raise FileNotFoundError(f"state.db nicht gefunden: {abs_path}")

    if verbose:
        print(f"[SQLite RO] Oeffne {abs_path} im Read-Only-Modus...", file=sys.stderr)

    uri = f"file:{urllib.parse.quote(str(abs_path))}?mode=ro"
    conn = sqlite3.connect(uri, uri=True, timeout=5.0)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("PRAGMA query_only = ON;")

        # Topic-Displaynamen analog zu topic-search aufloesen
        aliases_by_tid: dict[int, list[str]] = collections.defaultdict(list)
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='topics'").fetchone():
            for row in conn.execute("SELECT alias, topic_id FROM topics").fetchall():
                tid = int(row["topic_id"] or 0)
                alias = str(row["alias"] or "").strip()
                if tid > 0 and alias:
                    aliases_by_tid[tid].append(alias)

        titles_by_tid: dict[int, str] = {}
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_meta'").fetchone():
            for row in conn.execute("SELECT topic_id, title FROM topic_meta").fetchall():
                tid = int(row["topic_id"] or 0)
                title = str(row["title"] or "").strip()
                if tid > 0 and title:
                    titles_by_tid[tid] = title

        display_by_tid: dict[int, str] = {}
        for tid in set(aliases_by_tid) | set(titles_by_tid):
            if tid in titles_by_tid:
                display_by_tid[tid] = titles_by_tid[tid]
            elif aliases_by_tid[tid]:
                display_by_tid[tid] = _pick_display_name(list(dict.fromkeys(aliases_by_tid[tid])))

        all_rows = conn.execute("SELECT * FROM vod_index").fetchall()
        total_all_time = len(all_rows)
        dm = "recorded" if date_mode == "recorded" else "uploaded"
        year_filter = "" if year.lower() == "all" else f"{year}-"

        records: list[dict[str, Any]] = []
        for row in all_rows:
            date_rec = _iso_to_date_str(row["recorded_at"])
            date_up = _iso_to_date_str(row["finished_at"])
            eff_date = (date_up or date_rec) if dm == "uploaded" else (date_rec or date_up)
            if year_filter and not eff_date.startswith(year_filter):
                continue

            tid = int(row["topic_id"] or 0)
            try:
                mids = json.loads(row["message_ids_json"] or "[]")
                parts = max(1, len(mids)) if isinstance(mids, list) else 1
            except json.JSONDecodeError:
                parts = 1
            try:
                size_mb = float(row["size_mb"]) if row["size_mb"] not in (None, "", "N/A") else 0.0
            except (TypeError, ValueError):
                size_mb = 0.0

            keys = row.keys()
            source_val = str(row["source"] or "").strip().lower() if "source" in keys else ""
            records.append(
                {
                    "date_recorded": date_rec,
                    "date_uploaded": date_up,
                    "streamer": str(row["streamer"] or "").strip(),
                    "topic_name": display_by_tid.get(tid) or str(row["topic_name"] or "").strip(),
                    "topic_id": tid,
                    "title": str(row["title"] or "VOD").strip(),
                    "platform": str(row["platform"] or "").strip().lower(),
                    "source": source_val,
                    "duration": str(row["duration"] or "").strip(),
                    "size_mb": size_mb,
                    "parts": parts,
                    "message_id": int(row["message_id"] or 0),
                }
            )
    finally:
        conn.close()

    meta = {
        "source_type": "sqlite",
        "source_label": abs_path.name,
        "rev": "",
        "archive_all_time_vods": total_all_time,
        "archive_all_time_topics": len(display_by_tid),
    }
    return records, meta


# -------------------------------------------------------------- Aggregation


def aggregate_stats(
    records: list[dict[str, Any]],
    *,
    year: str = "2026",
    date_mode: str = "uploaded",
    source_meta: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Berechnet alle Wrapped-Kennzahlen aus den gelesenen VOD-Datensaetzen."""
    dm = "recorded" if date_mode == "recorded" else "uploaded"
    total_vods = len(records)
    total_mb = 0.0
    size_cnt = 0
    total_sec = 0.0
    dur_cnt = 0
    total_parts = 0
    multi_vods = 0

    by_day: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"count": 0, "mb": 0.0, "sec": 0.0, "parts": 0}
    )
    by_month: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"count": 0, "mb": 0.0, "sec": 0.0, "parts": 0}
    )
    by_platform: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"count": 0, "mb": 0.0, "sec": 0.0}
    )
    by_source: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"count": 0, "mb": 0.0}
    )
    by_streamer: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {
            "id": "",
            "name": "",
            "topic_id": 0,
            "count": 0,
            "mb": 0.0,
            "sec": 0.0,
            "parts": 0,
            "platforms": set(),
        }
    )
    weekday_counts = [0] * 7
    weekday_mb = [0.0] * 7
    topic_ids: set[int] = set()

    largest_vod: dict[str, Any] | None = None
    longest_vod: dict[str, Any] | None = None
    most_parts_vod: dict[str, Any] | None = None

    for item in records:
        mb = max(0.0, float(item.get("size_mb") or 0.0))
        if mb > 0:
            total_mb += mb
            size_cnt += 1

        sec = parse_duration_sec(item.get("duration"))
        if sec > 0:
            total_sec += sec
            dur_cnt += 1

        parts = max(1, int(item.get("parts") or 1))
        total_parts += parts
        if parts > 1:
            multi_vods += 1

        d_up = str(item.get("date_uploaded") or "")
        d_rec = str(item.get("date_recorded") or "")
        eff_day = (d_up or d_rec) if dm == "uploaded" else (d_rec or d_up)
        if eff_day:
            day_b = by_day[eff_day]
            day_b["count"] += 1
            day_b["mb"] += mb
            day_b["sec"] += sec
            day_b["parts"] += parts

            m_key = eff_day[:7]
            m_b = by_month[m_key]
            m_b["count"] += 1
            m_b["mb"] += mb
            m_b["sec"] += sec
            m_b["parts"] += parts

            try:
                wd = date.fromisoformat(eff_day).weekday()
                weekday_counts[wd] += 1
                weekday_mb[wd] += mb
            except ValueError:
                pass

        raw_plat = str(item.get("platform") or "").strip().lower()
        if raw_plat == "twitter":
            plat = "x"
        elif raw_plat:
            plat = raw_plat
        else:
            plat = "unbekannt"
        p_b = by_platform[plat]
        p_b["count"] += 1
        p_b["mb"] += mb
        p_b["sec"] += sec

        raw_src = str(item.get("source") or "").strip().lower()
        src = raw_src if raw_src in ("streamrecorder", "rss", "legacy", "manual") else "streamrecorder"
        s_b = by_source[src]
        s_b["count"] += 1
        s_b["mb"] += mb

        tid = int(item.get("topic_id") or 0)
        topic_name = str(item.get("topic_name") or "").strip()
        streamer_name = str(item.get("streamer") or "").strip()
        if tid > 0:
            topic_ids.add(tid)
            sid = f"topic:{tid}"
            display_name = topic_name or streamer_name or f"Topic #{tid}"
        else:
            nk = normalize_key(streamer_name or topic_name)
            sid = f"user:{nk}" if nk else ""
            display_name = streamer_name or topic_name

        if sid:
            st = by_streamer[sid]
            st["id"] = sid
            if not st["name"] or (topic_name and st["name"].startswith("@")):
                st["name"] = display_name
            st["topic_id"] = tid
            st["count"] += 1
            st["mb"] += mb
            st["sec"] += sec
            st["parts"] += parts
            if plat != "unbekannt":
                st["platforms"].add(plat)

        record_display = display_name or streamer_name or topic_name or "Unbekannt"
        if largest_vod is None or mb > largest_vod["size_mb"]:
            largest_vod = {
                "streamer": record_display,
                "size_mb": mb,
                "size_gb": mb / 1024.0,
                "duration_sec": sec,
                "parts": parts,
                "date": eff_day,
                "title": str(item.get("title") or "VOD"),
            }
        if longest_vod is None or sec > longest_vod["duration_sec"]:
            longest_vod = {
                "streamer": record_display,
                "size_mb": mb,
                "size_gb": mb / 1024.0,
                "duration_sec": sec,
                "parts": parts,
                "date": eff_day,
                "title": str(item.get("title") or "VOD"),
            }
        if most_parts_vod is None or parts > most_parts_vod["parts"]:
            most_parts_vod = {
                "streamer": record_display,
                "size_mb": mb,
                "size_gb": mb / 1024.0,
                "duration_sec": sec,
                "parts": parts,
                "date": eff_day,
                "title": str(item.get("title") or "VOD"),
            }

    first_day = min(by_day) if by_day else ""
    last_day = max(by_day) if by_day else ""
    if first_day and last_day:
        span_days = max(1, (date.fromisoformat(last_day) - date.fromisoformat(first_day)).days + 1)
    else:
        span_days = 1
    active_days = len(by_day)

    # 1 GB = 1024 MB (wie in topic-search), 1 TB = 1024 GB
    dl_gb = total_mb / 1024.0
    ul_gb = total_mb / 1024.0
    traffic_gb = dl_gb + ul_gb

    # Mbit/s: Bytes * 8 / Sekunden / 1e6 (SI-Netzwerkdurchsatz)
    span_seconds = span_days * 86400.0
    avg_dl_mbps = (total_mb * 1024.0 * 1024.0 * 8.0) / span_seconds / 1e6
    avg_ul_mbps = avg_dl_mbps
    avg_traffic_mbps = avg_dl_mbps + avg_ul_mbps

    # Monate aufbereiten
    months_list: list[dict[str, Any]] = []
    for m_key in sorted(by_month):
        mv = by_month[m_key]
        yr = int(m_key[:4])
        mo = int(m_key[5:7])
        # Tage im Monat bestimmen
        if mo == 12:
            days_in_month = 31
        else:
            days_in_month = (date(yr, mo + 1, 1) - date(yr, mo, 1)).days
        m_dl_gb = mv["mb"] / 1024.0
        m_traffic_gb = m_dl_gb * 2.0
        m_mbps = (mv["mb"] * 2.0 * 1024.0 * 1024.0 * 8.0) / (days_in_month * 86400.0) / 1e6
        months_list.append(
            {
                "key": m_key,
                "label": _MONTH_SHORT_DE.get(m_key[5:7], m_key[5:7]),
                "full_label": f"{_MONTH_FULL_DE.get(m_key[5:7], m_key[5:7])} {m_key[:4]}",
                "count": mv["count"],
                "parts": mv["parts"],
                "dl_gb": m_dl_gb,
                "ul_gb": m_dl_gb,
                "traffic_gb": m_traffic_gb,
                "hours": mv["sec"] / 3600.0,
                "traffic_mbps": m_mbps,
                "daily_traffic_gb": m_traffic_gb / days_in_month,
            }
        )

    peak_month = (
        max(months_list, key=lambda m: m["traffic_gb"])
        if months_list
        else {
            "key": "",
            "label": "–",
            "full_label": "–",
            "count": 0,
            "dl_gb": 0.0,
            "traffic_gb": 0.0,
            "traffic_mbps": 0.0,
            "daily_traffic_gb": 0.0,
        }
    )

    if by_day:
        p_day_vol_key, p_day_vol_val = max(by_day.items(), key=lambda kv: kv[1]["mb"])
        peak_day_volume = {
            "date": p_day_vol_key,
            "count": p_day_vol_val["count"],
            "dl_gb": p_day_vol_val["mb"] / 1024.0,
            "traffic_gb": (p_day_vol_val["mb"] * 2.0) / 1024.0,
            "traffic_mbps": (p_day_vol_val["mb"] * 2.0 * 1024.0 * 1024.0 * 8.0) / 86400.0 / 1e6,
        }
        p_day_cnt_key, p_day_cnt_val = max(by_day.items(), key=lambda kv: (kv[1]["count"], kv[1]["mb"]))
        peak_day_count = {
            "date": p_day_cnt_key,
            "count": p_day_cnt_val["count"],
            "dl_gb": p_day_cnt_val["mb"] / 1024.0,
            "traffic_gb": (p_day_cnt_val["mb"] * 2.0) / 1024.0,
        }
    else:
        peak_day_volume = {"date": "", "count": 0, "dl_gb": 0.0, "traffic_gb": 0.0, "traffic_mbps": 0.0}
        peak_day_count = {"date": "", "count": 0, "dl_gb": 0.0, "traffic_gb": 0.0}

    # Q4-Anteil (Okt-Dez) falls Jahresansicht
    q4_months = [m for m in months_list if m["key"].endswith(("-10", "-11", "-12"))]
    q4_vods = sum(m["count"] for m in q4_months)
    q4_dl_gb = sum(m["dl_gb"] for m in q4_months)
    q4_pct = (q4_vods / total_vods * 100.0) if total_vods else 0.0

    # Plattformen sortiert (bekannte Plattformen zuerst, unbekannt am Ende)
    platforms_list = []
    for p_id, pv in sorted(
        by_platform.items(),
        key=lambda kv: (kv[0] == "unbekannt", -kv[1]["count"], kv[0]),
    ):
        label, color = _PLATFORM_META.get(p_id, (p_id.capitalize(), "#94a3b8"))
        platforms_list.append(
            {
                "id": p_id,
                "label": label,
                "color": color,
                "count": pv["count"],
                "pct": (pv["count"] / total_vods * 100.0) if total_vods else 0.0,
                "dl_gb": pv["mb"] / 1024.0,
            }
        )

    # Top Streamer
    streamer_rows = [
        {
            "id": st["id"],
            "name": st["name"],
            "topic_id": st["topic_id"],
            "count": st["count"],
            "dl_gb": st["mb"] / 1024.0,
            "hours": st["sec"] / 3600.0,
            "parts": st["parts"],
            "platforms": sorted(st["platforms"]),
        }
        for st in by_streamer.values()
        if st["count"] > 0
    ]
    top_by_size = sorted(streamer_rows, key=lambda x: (-x["dl_gb"], -x["count"], x["name"].lower()))[:5]
    top_by_count = sorted(streamer_rows, key=lambda x: (-x["count"], -x["dl_gb"], x["name"].lower()))[:5]

    weekdays_list = [
        {
            "label": _WEEKDAY_DE[i],
            "count": weekday_counts[i],
            "dl_gb": weekday_mb[i] / 1024.0,
        }
        for i in range(7)
    ]

    known_platforms = [p for p in platforms_list if p["id"] != "unbekannt"]

    return {
        "year": year,
        "date_mode": dm,
        "generated_at": datetime.now(timezone.utc).strftime("%d.%m.%Y %H:%M UTC"),
        "source_meta": source_meta or {},
        "period": {
            "first_day": first_day,
            "last_day": last_day,
            "span_days": span_days,
            "active_days": active_days,
        },
        "totals": {
            "vods": total_vods,
            "parts": total_parts,
            "multi_vods": multi_vods,
            "streamers": len(streamer_rows),
            "topics": len(topic_ids),
            "platforms_count": len(known_platforms),
            "dl_gb": dl_gb,
            "ul_gb": ul_gb,
            "traffic_gb": traffic_gb,
            "avg_vod_mb": (total_mb / size_cnt) if size_cnt else 0.0,
            "avg_duration_min": (total_sec / dur_cnt / 60.0) if dur_cnt else 0.0,
            "total_hours": total_sec / 3600.0,
            "total_days": total_sec / 86400.0,
            "total_years": total_sec / (86400.0 * 365.0),
            "avg_vods_per_day": total_vods / span_days,
            "avg_dl_gb_per_day": dl_gb / span_days,
            "avg_ul_gb_per_day": ul_gb / span_days,
            "avg_traffic_gb_per_day": traffic_gb / span_days,
            "avg_dl_mbps": avg_dl_mbps,
            "avg_ul_mbps": avg_ul_mbps,
            "avg_traffic_mbps": avg_traffic_mbps,
        },
        "q4": {
            "vods": q4_vods,
            "dl_gb": q4_dl_gb,
            "pct": q4_pct,
        },
        "months": months_list,
        "peak_month": peak_month,
        "peak_day_volume": peak_day_volume,
        "peak_day_count": peak_day_count,
        "weekdays": weekdays_list,
        "platforms": platforms_list,
        "top_by_size": top_by_size,
        "top_by_count": top_by_count,
        "records": {
            "largest_vod": largest_vod,
            "longest_vod": longest_vod,
            "most_parts_vod": most_parts_vod,
        },
    }


# ------------------------------------------------------------ HTML / SVG UI


def _nice_axis_max(value: float, steps: int = 4) -> float:
    """Berechnet ein sauber durch `steps` teilbares oberes Achsenlimit."""
    if value <= 0:
        return float(steps)
    raw_step = (value * 1.16) / steps
    magnitude = 10.0 ** int(len(str(int(max(1, raw_step)))) - 1) if raw_step >= 1 else 0.1
    for mult in (1.0, 1.5, 2.0, 2.5, 3.0, 4.0, 5.0, 6.0, 8.0, 10.0):
        cand_step = mult * magnitude
        if cand_step >= raw_step:
            return cand_step * steps
    return raw_step * steps


def _build_monthly_svg(months: list[dict[str, Any]], peak_key: str) -> str:
    """Erzeugt ein gestochen scharfes Dual-Series SVG (Balken=Traffic TB, Linie=VODs)."""
    w, h = 1044, 276
    pad_l, pad_r, pad_t, pad_b = 58, 56, 48, 32
    plot_w = w - pad_l - pad_r
    plot_h = h - pad_t - pad_b

    if not months:
        return (
            f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg">'
            '<text x="50%" y="50%" fill="#8b8f9c" text-anchor="middle" font-size="16">Keine Monatsdaten</text>'
            "</svg>"
        )

    max_traffic_tb = max((m["traffic_gb"] / 1024.0 for m in months), default=1.0)
    max_vods = max((m["count"] for m in months), default=1)
    y_max_tb = _nice_axis_max(max_traffic_tb, steps=4)
    y_max_vods = _nice_axis_max(float(max_vods), steps=4)

    parts: list[str] = [
        f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg">',
        "<defs>",
        '  <linearGradient id="barNormal" x1="0" y1="0" x2="0" y2="1">',
        '    <stop offset="0%" stop-color="#818cf8" stop-opacity="0.95"/>',
        '    <stop offset="100%" stop-color="#4f46e5" stop-opacity="0.42"/>',
        "  </linearGradient>",
        '  <linearGradient id="barPeak" x1="0" y1="0" x2="0" y2="1">',
        '    <stop offset="0%" stop-color="#22d3ee" stop-opacity="1"/>',
        '    <stop offset="55%" stop-color="#6366f1" stop-opacity="0.92"/>',
        '    <stop offset="100%" stop-color="#4f46e5" stop-opacity="0.52"/>',
        "  </linearGradient>",
        '  <linearGradient id="lineGrad" x1="0" y1="0" x2="1" y2="0">',
        '    <stop offset="0%" stop-color="#34d399"/>',
        '    <stop offset="100%" stop-color="#22d3ee"/>',
        "  </linearGradient>",
        '  <filter id="glowCyan" x="-30%" y="-30%" width="160%" height="160%">',
        '    <feGaussianBlur stdDeviation="3.5" result="blur"/>',
        '    <feMerge><feMergeNode in="blur"/><feMergeNode in="SourceGraphic"/></feMerge>',
        "  </filter>",
        "</defs>",
    ]

    # Horizontale Gitterlinien + linke (TB) & rechte (VODs) Achsenbeschriftung
    grid_steps = 4
    for i in range(grid_steps + 1):
        frac = i / grid_steps
        y = pad_t + plot_h * (1.0 - frac)
        tb_val = y_max_tb * frac
        vod_val = y_max_vods * frac
        stroke = "rgba(255,255,255,0.12)" if i == 0 else "rgba(255,255,255,0.06)"
        dash = "" if i == 0 else ' stroke-dasharray="4 5"'
        parts.append(
            f'<line x1="{pad_l}" y1="{y:.1f}" x2="{w - pad_r}" y2="{y:.1f}" stroke="{stroke}" stroke-width="1"{dash}/>'
        )
        tb_label = f"{fmt_int_de(tb_val)} TB" if tb_val >= 1 else (f"{fmt_dec_de(tb_val, 1)} TB" if tb_val > 0 else "0")
        parts.append(
            f'<text x="{pad_l - 10}" y="{y + 4:.1f}" fill="#8b8f9c" font-size="11.5" font-weight="600" text-anchor="end">{tb_label}</text>'
        )
        if vod_val >= 1000:
            v_lbl = f"{fmt_dec_de(vod_val / 1000.0, 1).replace(',0', '')}k"
        else:
            v_lbl = str(int(round(vod_val)))
        parts.append(
            f'<text x="{w - pad_r + 10}" y="{y + 4:.1f}" fill="#5eead4" fill-opacity="0.78" font-size="11.5" font-weight="600" text-anchor="start">{v_lbl}</text>'
        )

    n = len(months)
    slot_w = plot_w / n
    bar_w = min(74.0, max(24.0, slot_w * 0.54))

    line_points: list[tuple[float, float, dict[str, Any]]] = []

    for idx, m in enumerate(months):
        cx = pad_l + slot_w * (idx + 0.5)
        traffic_tb = m["traffic_gb"] / 1024.0
        bar_h = max(4.0, (traffic_tb / y_max_tb) * plot_h) if traffic_tb > 0 else 2.0
        bx = cx - bar_w / 2.0
        by = pad_t + plot_h - bar_h
        is_peak = m["key"] == peak_key
        fill = "url(#barPeak)" if is_peak else "url(#barNormal)"
        stroke_col = "#67e8f9" if is_peak else "#818cf8"
        stroke_op = "0.75" if is_peak else "0.28"

        # Balken (Gesamtdurchsatz DL+UL)
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bar_h:.1f}" rx="8" fill="{fill}" stroke="{stroke_col}" stroke-opacity="{stroke_op}" stroke-width="1"/>'
        )
        # X-Achsen-Label (Monat)
        lbl_col = "#f4f4f5" if is_peak else "#a1a1aa"
        lbl_wt = "800" if is_peak else "600"
        parts.append(
            f'<text x="{cx:.1f}" y="{h - 10}" fill="{lbl_col}" font-size="13.5" font-weight="{lbl_wt}" text-anchor="middle">{html.escape(m["label"])}</text>'
        )

        # Datenlabel sauber oberhalb von Balken UND Trendlinie (ohne Ueberlappung)
        vol_txt = fmt_volume_gb(m["traffic_gb"], decimals_tb=1, decimals_gb=0)
        ly = pad_t + plot_h - (m["count"] / y_max_vods) * plot_h
        line_points.append((cx, ly, m))

        top_anchor = min(by, ly - 6.0)
        vod_label_y = max(27.0, top_anchor - 9.0)
        vol_label_y = vod_label_y - 14.0
        parts.append(
            f'<text x="{cx:.1f}" y="{vol_label_y:.1f}" fill="{"#e0f2fe" if is_peak else "#e4e4e7"}" font-size="12" font-weight="800" text-anchor="middle">{vol_txt}</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{vod_label_y:.1f}" fill="#5eead4" font-size="10.5" font-weight="600" text-anchor="middle">{fmt_int_de(m["count"])} VODs</text>'
        )

    # Trendlinie (VOD-Anzahl)
    if len(line_points) >= 2:
        path_d = " ".join(
            f"{'M' if i == 0 else 'L'} {px:.1f} {py:.1f}"
            for i, (px, py, _) in enumerate(line_points)
        )
        parts.append(
            f'<path d="{path_d}" fill="none" stroke="url(#lineGrad)" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" filter="url(#glowCyan)"/>'
        )

    for px, py, m in line_points:
        is_peak = m["key"] == peak_key
        r = 5.5 if is_peak else 4.2
        parts.append(
            f'<circle cx="{px:.1f}" cy="{py:.1f}" r="{r}" fill="#09090b" stroke="#22d3ee" stroke-width="2.6"/>'
        )

    parts.append("</svg>")
    return "\n".join(parts)


def _build_weekday_svg(weekdays: list[dict[str, Any]]) -> str:
    """Kompaktes Wochentags-Balkendiagramm (Mo-So)."""
    w, h = 640, 86
    max_cnt = max((d["count"] for d in weekdays), default=1)
    peak_cnt = max_cnt
    slot_w = w / max(1, len(weekdays))
    bar_w = 52.0
    max_bar_h = 44.0
    base_y = 64.0

    parts = [f'<svg viewBox="0 0 {w} {h}" width="{w}" height="{h}" xmlns="http://www.w3.org/2000/svg">']
    for idx, wd in enumerate(weekdays):
        cx = slot_w * (idx + 0.5)
        bh = max(4.0, (wd["count"] / max_cnt) * max_bar_h) if wd["count"] else 3.0
        bx = cx - bar_w / 2.0
        by = base_y - bh
        is_peak = wd["count"] == peak_cnt and peak_cnt > 0
        fill = "#22d3ee" if is_peak else "#6366f1"
        op = "0.95" if is_peak else "0.52"
        parts.append(
            f'<rect x="{bx:.1f}" y="{by:.1f}" width="{bar_w:.1f}" height="{bh:.1f}" rx="6" fill="{fill}" fill-opacity="{op}"/>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{by - 6:.1f}" fill="{"#e0f2fe" if is_peak else "#a1a1aa"}" font-size="11" font-weight="700" text-anchor="middle">{fmt_int_de(wd["count"])}</text>'
        )
        parts.append(
            f'<text x="{cx:.1f}" y="{h - 4}" fill="{"#f4f4f5" if is_peak else "#8b8f9c"}" font-size="11.5" font-weight="{"800" if is_peak else "600"}" text-anchor="middle">{wd["label"]}</text>'
        )
    parts.append("</svg>")
    return "\n".join(parts)


def render_wrapped_html(stats: dict[str, Any]) -> str:
    """Baut das eigenstaendige 1920x1080 Full-HD HTML-Dokument fuer RippersArchiv Wrapped."""
    year_label = "ALL-TIME" if str(stats["year"]).lower() == "all" else str(stats["year"])
    t = stats["totals"]
    p = stats["period"]
    pm = stats["peak_month"]
    pdv = stats["peak_day_volume"]
    pdc = stats["peak_day_count"]
    q4 = stats["q4"]
    recs = stats["records"]
    src_meta = stats.get("source_meta") or {}

    period_str = (
        f"{fmt_date_de(p['first_day'])} – {fmt_date_de(p['last_day'])} · {fmt_int_de(p['span_days'])} Betriebstage"
        if p["first_day"] and p["last_day"]
        else "Keine Zeitraumsdaten"
    )

    monthly_svg = _build_monthly_svg(stats["months"], pm.get("key") or "")
    weekday_svg = _build_weekday_svg(stats["weekdays"])
    peak_wd = max(stats["weekdays"], key=lambda d: d["count"]) if stats["weekdays"] else {"label": "–", "count": 0}
    peak_wd_str = f"Peak: {peak_wd['label']} ({fmt_int_de(peak_wd['count'])})"

    # Durchsatz-Vergleichsbalken (skaliert auf Peak-Tag)
    max_mbps = max(pdv["traffic_mbps"], pm["traffic_mbps"], t["avg_traffic_mbps"], 1.0)
    throughput_rows = [
        (
            "Jahresschnitt (24/7)",
            f"{fmt_dec_de(t['avg_traffic_mbps'], 1)} Mbit/s",
            f"Ø {fmt_volume_gb(t['avg_traffic_gb_per_day'], 2, 1)} / Tag",
            t["avg_traffic_mbps"] / max_mbps * 100.0,
            "linear-gradient(90deg, #6366f1, #818cf8)",
        ),
        (
            f"Peak-Monat ({pm['label']})",
            f"{fmt_dec_de(pm['traffic_mbps'], 1)} Mbit/s",
            f"Ø {fmt_volume_gb(pm['daily_traffic_gb'], 2, 1)} / Tag",
            pm["traffic_mbps"] / max_mbps * 100.0,
            "linear-gradient(90deg, #8b5cf6, #22d3ee)",
        ),
        (
            f"Peak-Tag ({fmt_date_de(pdv['date'])})",
            f"{fmt_dec_de(pdv['traffic_mbps'], 1)} Mbit/s",
            f"{fmt_volume_gb(pdv['traffic_gb'], 2, 1)} an 1 Tag",
            100.0,
            "linear-gradient(90deg, #10b981, #22d3ee)",
        ),
    ]
    throughput_html = "\n".join(
        f"""
        <div class="tp-row">
          <div class="tp-head">
            <span class="tp-label">{html.escape(lbl)}</span>
            <span class="tp-val"><strong>{html.escape(val)}</strong> <span class="tp-sub">· {html.escape(sub)}</span></span>
          </div>
          <div class="bar-track"><div class="bar-fill" style="width:{max(6.0, pct):.1f}%;background:{grad};"></div></div>
        </div>
        """
        for lbl, val, sub, pct, grad in throughput_rows
    )

    # Top-Streamer-Listen
    def render_leaderboard(rows: list[dict[str, Any]], mode: str) -> str:
        if not rows:
            return '<div class="empty">Keine Daten</div>'
        max_val = max((r["dl_gb"] if mode == "size" else r["count"]) for r in rows) or 1.0
        out = []
        for idx, r in enumerate(rows, start=1):
            val = r["dl_gb"] if mode == "size" else r["count"]
            pct = max(8.0, val / max_val * 100.0)
            primary = fmt_volume_gb(r["dl_gb"], 2, 0) if mode == "size" else f"{fmt_int_de(r['count'])} VODs"
            secondary = (
                f"{fmt_int_de(r['count'])} VODs · {fmt_int_de(r['hours'])} h"
                if mode == "size"
                else f"{fmt_volume_gb(r['dl_gb'], 2, 0)} · {fmt_int_de(r['hours'])} h"
            )
            rank_cls = f"rank rank-{idx}" if idx <= 3 else "rank"
            bar_grad = (
                "linear-gradient(90deg, #6366f1, #22d3ee)"
                if mode == "size"
                else "linear-gradient(90deg, #a855f7, #ec4899)"
            )
            out.append(
                f"""
                <div class="lb-item">
                  <div class="{rank_cls}">#{idx}</div>
                  <div class="lb-body">
                    <div class="lb-top">
                      <span class="lb-name">{html.escape(_truncate(r['name'], 22))}</span>
                      <span class="lb-metric"><strong>{html.escape(primary)}</strong> <span class="lb-meta">{html.escape(secondary)}</span></span>
                    </div>
                    <div class="lb-track"><div class="lb-fill" style="width:{pct:.1f}%;background:{bar_grad};"></div></div>
                  </div>
                </div>
                """
            )
        return "\n".join(out)

    lb_size_html = render_leaderboard(stats["top_by_size"], "size")
    lb_count_html = render_leaderboard(stats["top_by_count"], "count")

    # Plattform-Segment-Balken + Chips
    platforms = stats["platforms"]
    top_plats = platforms[:3]
    rest_plats = platforms[3:]
    rest_cnt = sum(x["count"] for x in rest_plats)
    rest_pct = sum(x["pct"] for x in rest_plats)
    plat_display = list(top_plats)
    if rest_cnt > 0:
        plat_display.append(
            {
                "id": "other",
                "label": f"+{len(rest_plats)} Weitere",
                "color": "#64748b",
                "count": rest_cnt,
                "pct": rest_pct,
            }
        )

    seg_html = "".join(
        f'<div class="plat-seg" style="width:{max(1.5, x["pct"]):.2f}%;background:{x["color"]};"></div>'
        for x in plat_display
        if x["count"] > 0
    )
    plat_chips_html = "".join(
        f"""
        <div class="plat-chip">
          <span class="plat-dot" style="background:{x['color']};"></span>
          <span class="plat-name">{html.escape(x['label'])}</span>
          <span class="plat-pct">{fmt_dec_de(x['pct'], 1)}%</span>
          <span class="plat-cnt">({fmt_int_de(x['count'])})</span>
        </div>
        """
        for x in plat_display
    )

    largest = recs.get("largest_vod") or {"streamer": "–", "size_gb": 0.0, "parts": 0, "date": ""}
    longest = recs.get("longest_vod") or {"streamer": "–", "duration_sec": 0.0, "size_gb": 0.0, "date": ""}

    source_badge = src_meta.get("source_label") or "Prod"
    mode_label = "Upload-Datum" if stats["date_mode"] == "uploaded" else "Aufnahmedatum"

    return f"""<!DOCTYPE html>
<html lang="de">
<head>
<meta charset="UTF-8">
<title>RippersArchiv Bot Wrapped {html.escape(year_label)}</title>
<style>
  * {{
    box-sizing: border-box;
    margin: 0;
    padding: 0;
  }}

  html, body {{
    width: 1920px;
    height: 1080px;
    overflow: hidden;
    background: #08090e;
    color: #f4f4f5;
    font-family: 'Ubuntu Sans', 'Ubuntu', 'Inter', 'DejaVu Sans', -apple-system, sans-serif;
    -webkit-font-smoothing: antialiased;
  }}

  .canvas {{
    position: relative;
    width: 1920px;
    height: 1080px;
    padding: 28px 40px;
    display: flex;
    flex-direction: column;
    gap: 16px;
    background:
      radial-gradient(960px 540px at 8% -6%, rgba(99, 102, 241, 0.24), transparent 62%),
      radial-gradient(880px 520px at 94% -4%, rgba(34, 211, 238, 0.18), transparent 60%),
      radial-gradient(760px 480px at 52% 108%, rgba(168, 85, 247, 0.15), transparent 62%),
      linear-gradient(160deg, #090a10 0%, #0b0d16 55%, #090a10 100%);
  }}

  /* Dezentes Punkt-Raster im Hintergrund */
  .canvas::before {{
    content: "";
    position: absolute;
    inset: 0;
    background-image: radial-gradient(rgba(255, 255, 255, 0.04) 1px, transparent 1px);
    background-size: 28px 28px;
    pointer-events: none;
  }}

  .canvas > * {{
    position: relative;
    z-index: 1;
  }}

  /* ---------------- Header ---------------- */
  .header {{
    height: 70px;
    display: flex;
    align-items: center;
    justify-content: space-between;
  }}

  .brand {{
    display: flex;
    align-items: center;
    gap: 18px;
  }}

  .logo-badge {{
    width: 56px;
    height: 56px;
    border-radius: 16px;
    background: linear-gradient(135deg, #6366f1 0%, #8b5cf6 48%, #22d3ee 100%);
    display: flex;
    align-items: center;
    justify-content: center;
    box-shadow: 0 10px 28px rgba(99, 102, 241, 0.42), inset 0 1px 1px rgba(255, 255, 255, 0.35);
    flex-shrink: 0;
  }}

  .title-block h1 {{
    font-size: 34px;
    font-weight: 800;
    letter-spacing: -0.028em;
    line-height: 1.08;
    color: #ffffff;
  }}

  .title-block h1 .year-grad {{
    background: linear-gradient(90deg, #818cf8 0%, #22d3ee 60%, #34d399 100%);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
  }}

  .title-block .subtitle {{
    margin-top: 4px;
    font-size: 14.5px;
    color: #a1a1aa;
    font-weight: 500;
    letter-spacing: 0.01em;
  }}

  .header-pills {{
    display: flex;
    align-items: center;
    gap: 12px;
  }}

  .pill {{
    display: inline-flex;
    align-items: center;
    gap: 8px;
    padding: 9px 16px;
    border-radius: 999px;
    background: rgba(24, 26, 36, 0.84);
    border: 1px solid rgba(255, 255, 255, 0.11);
    font-size: 13px;
    font-weight: 700;
    color: #e4e4e7;
    letter-spacing: 0.03em;
    text-transform: uppercase;
  }}

  .pill .dot {{
    width: 9px;
    height: 9px;
    border-radius: 50%;
    background: #10b981;
    box-shadow: 0 0 10px #10b981;
  }}

  .pill.accent {{
    background: linear-gradient(135deg, rgba(99, 102, 241, 0.22), rgba(34, 211, 238, 0.16));
    border-color: rgba(34, 211, 238, 0.35);
    color: #cffafe;
  }}

  /* ---------------- Hero KPI Row ---------------- */
  .kpi-grid {{
    height: 162px;
    display: grid;
    grid-template-columns: 1.24fr 1fr 1fr 1fr 1fr;
    gap: 16px;
  }}

  .kpi-card {{
    position: relative;
    border-radius: 20px;
    padding: 20px 22px 18px;
    background: linear-gradient(180deg, rgba(22, 24, 34, 0.92) 0%, rgba(16, 18, 26, 0.94) 100%);
    border: 1px solid rgba(255, 255, 255, 0.09);
    display: flex;
    flex-direction: column;
    justify-content: space-between;
    overflow: hidden;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.32);
  }}

  .kpi-card.hero {{
    background: linear-gradient(145deg, rgba(79, 70, 229, 0.26) 0%, rgba(18, 21, 34, 0.96) 55%, rgba(14, 116, 144, 0.24) 100%);
    border: 1px solid rgba(34, 211, 238, 0.34);
    box-shadow: 0 14px 36px rgba(99, 102, 241, 0.22);
  }}

  .kpi-card::after {{
    content: "";
    position: absolute;
    top: 0;
    left: 22px;
    right: 22px;
    height: 2px;
    border-radius: 2px;
    background: var(--kpi-accent, rgba(99, 102, 241, 0.55));
  }}

  .kpi-top {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 8px;
  }}

  .kpi-label {{
    font-size: 13px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.07em;
    color: #a1a1aa;
  }}

  .kpi-badge {{
    font-size: 11.5px;
    font-weight: 700;
    padding: 3px 9px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.07);
    color: #d4d4d8;
    white-space: nowrap;
  }}

  .kpi-value {{
    font-size: 46px;
    font-weight: 800;
    letter-spacing: -0.03em;
    line-height: 1.05;
    color: #ffffff;
  }}

  .kpi-card.hero .kpi-value {{
    font-size: 50px;
    background: linear-gradient(90deg, #ffffff 0%, #a5f3fc 60%, #67e8f9 100%);
    -webkit-background-clip: text;
    -webkit-text-fill-color: transparent;
  }}

  .kpi-sub {{
    font-size: 13.5px;
    color: #a1a1aa;
    font-weight: 500;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}

  .kpi-sub strong {{
    color: #e4e4e7;
    font-weight: 700;
  }}

  /* ---------------- Main Row ---------------- */
  .main-grid {{
    height: 428px;
    display: grid;
    grid-template-columns: 1120px 1fr;
    gap: 16px;
  }}

  .card {{
    border-radius: 20px;
    padding: 20px 24px;
    background: linear-gradient(180deg, rgba(20, 22, 32, 0.92) 0%, rgba(14, 16, 24, 0.95) 100%);
    border: 1px solid rgba(255, 255, 255, 0.09);
    display: flex;
    flex-direction: column;
    box-shadow: 0 12px 32px rgba(0, 0, 0, 0.28);
    overflow: hidden;
  }}

  .card-head {{
    display: flex;
    align-items: center;
    justify-content: space-between;
    margin-bottom: 12px;
    gap: 12px;
  }}

  .card-title {{
    font-size: 18px;
    font-weight: 800;
    letter-spacing: -0.015em;
    color: #f4f4f5;
  }}

  .card-sub {{
    font-size: 12.5px;
    color: #8b8f9c;
    font-weight: 600;
  }}

  .legend {{
    display: flex;
    align-items: center;
    gap: 16px;
    font-size: 12.5px;
    font-weight: 600;
    color: #d4d4d8;
  }}

  .legend-item {{
    display: inline-flex;
    align-items: center;
    gap: 7px;
  }}

  .leg-swatch {{
    width: 12px;
    height: 12px;
    border-radius: 3px;
  }}

  .leg-line {{
    width: 16px;
    height: 3px;
    border-radius: 2px;
    background: #22d3ee;
  }}

  .chart-wrap {{
    flex: 1;
    display: flex;
    align-items: center;
    justify-content: center;
  }}

  .chart-callout {{
    margin-top: 8px;
    padding: 10px 16px;
    border-radius: 12px;
    background: rgba(99, 102, 241, 0.11);
    border: 1px solid rgba(99, 102, 241, 0.24);
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 13px;
    color: #d4d4d8;
  }}

  .chart-callout strong {{
    color: #ffffff;
  }}

  .callout-pill {{
    padding: 3px 10px;
    border-radius: 999px;
    background: rgba(34, 211, 238, 0.16);
    color: #67e8f9;
    font-weight: 700;
    font-size: 12px;
  }}

  /* ---------------- Transfer / Throughput Card ---------------- */
  .io-grid {{
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 12px;
    margin-bottom: 14px;
  }}

  .io-box {{
    border-radius: 14px;
    padding: 13px 16px;
    background: rgba(255, 255, 255, 0.035);
    border: 1px solid rgba(255, 255, 255, 0.08);
  }}

  .io-box.dl {{
    border-left: 3px solid #22d3ee;
  }}

  .io-box.ul {{
    border-left: 3px solid #818cf8;
  }}

  .io-head {{
    font-size: 12px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #a1a1aa;
    margin-bottom: 4px;
  }}

  .io-val {{
    font-size: 27px;
    font-weight: 800;
    letter-spacing: -0.025em;
    color: #ffffff;
    line-height: 1.1;
  }}

  .io-meta {{
    margin-top: 4px;
    font-size: 12px;
    color: #9ca3af;
    font-weight: 600;
  }}

  .tp-list {{
    display: flex;
    flex-direction: column;
    gap: 11px;
    margin-bottom: 14px;
  }}

  .tp-head {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    font-size: 12.5px;
    margin-bottom: 5px;
  }}

  .tp-label {{
    color: #d4d4d8;
    font-weight: 600;
  }}

  .tp-val strong {{
    color: #ffffff;
    font-weight: 800;
  }}

  .tp-sub {{
    color: #8b8f9c;
    font-weight: 600;
  }}

  .bar-track {{
    height: 9px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.07);
    overflow: hidden;
  }}

  .bar-fill {{
    height: 100%;
    border-radius: 999px;
  }}

  .weekday-block {{
    margin-top: auto;
    padding-top: 10px;
    border-top: 1px solid rgba(255, 255, 255, 0.07);
  }}

  .weekday-title {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    font-size: 12px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #8b8f9c;
    margin-bottom: 4px;
  }}

  /* ---------------- Bottom 3-Column Row ---------------- */
  .bottom-grid {{
    height: 286px;
    display: grid;
    grid-template-columns: 1fr 1fr 1.04fr;
    gap: 16px;
  }}

  .lb-list {{
    display: flex;
    flex-direction: column;
    gap: 11px;
    margin-top: 2px;
  }}

  .lb-item {{
    display: flex;
    align-items: center;
    gap: 12px;
  }}

  .rank {{
    width: 30px;
    height: 30px;
    border-radius: 9px;
    background: rgba(255, 255, 255, 0.06);
    color: #a1a1aa;
    font-size: 12.5px;
    font-weight: 800;
    display: flex;
    align-items: center;
    justify-content: center;
    flex-shrink: 0;
  }}

  .rank-1 {{
    background: linear-gradient(135deg, #f59e0b, #fbbf24);
    color: #18181b;
    box-shadow: 0 4px 12px rgba(245, 158, 11, 0.35);
  }}

  .rank-2 {{
    background: linear-gradient(135deg, #cbd5e1, #94a3b8);
    color: #0f172a;
  }}

  .rank-3 {{
    background: linear-gradient(135deg, #d97706, #b45309);
    color: #fff7ed;
  }}

  .lb-body {{
    flex: 1;
    min-width: 0;
  }}

  .lb-top {{
    display: flex;
    justify-content: space-between;
    align-items: baseline;
    gap: 8px;
    margin-bottom: 5px;
  }}

  .lb-name {{
    font-size: 14px;
    font-weight: 700;
    color: #f4f4f5;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}

  .lb-metric {{
    font-size: 13px;
    white-space: nowrap;
  }}

  .lb-metric strong {{
    color: #ffffff;
    font-weight: 800;
  }}

  .lb-meta {{
    color: #8b8f9c;
    font-size: 11.5px;
    font-weight: 600;
    margin-left: 4px;
  }}

  .lb-track {{
    height: 7px;
    border-radius: 999px;
    background: rgba(255, 255, 255, 0.07);
    overflow: hidden;
  }}

  .lb-fill {{
    height: 100%;
    border-radius: 999px;
  }}

  /* ---------------- Platforms & Records ---------------- */
  .plat-bar {{
    height: 11px;
    min-height: 11px;
    flex-shrink: 0;
    border-radius: 999px;
    overflow: hidden;
    display: flex;
    gap: 2px;
    background: rgba(255, 255, 255, 0.06);
    margin-bottom: 8px;
  }}

  .plat-seg {{
    height: 100%;
  }}

  .plat-chips {{
    flex-shrink: 0;
    display: flex;
    flex-wrap: wrap;
    gap: 5px 12px;
    margin-bottom: 10px;
  }}

  .plat-chip {{
    display: inline-flex;
    align-items: center;
    gap: 5px;
    font-size: 11.5px;
  }}

  .plat-dot {{
    width: 8px;
    height: 8px;
    border-radius: 50%;
  }}

  .plat-name {{
    color: #e4e4e7;
    font-weight: 700;
  }}

  .plat-pct {{
    color: #ffffff;
    font-weight: 800;
  }}

  .plat-cnt {{
    color: #8b8f9c;
    font-weight: 600;
  }}

  .records-grid {{
    flex-shrink: 0;
    display: grid;
    grid-template-columns: 1fr 1fr;
    gap: 9px;
    margin-top: auto;
  }}

  .rec-tile {{
    border-radius: 12px;
    padding: 9px 12px;
    background: rgba(255, 255, 255, 0.038);
    border: 1px solid rgba(255, 255, 255, 0.075);
  }}

  .rec-k {{
    font-size: 11px;
    font-weight: 700;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: #8b8f9c;
  }}

  .rec-v {{
    margin-top: 3px;
    font-size: 18px;
    font-weight: 800;
    color: #ffffff;
    letter-spacing: -0.02em;
  }}

  .rec-s {{
    margin-top: 2px;
    font-size: 11.5px;
    color: #a1a1aa;
    font-weight: 600;
    white-space: nowrap;
    overflow: hidden;
    text-overflow: ellipsis;
  }}

  /* ---------------- Footer ---------------- */
  .footer {{
    height: 20px;
    margin-top: -6px;
    display: flex;
    align-items: center;
    justify-content: space-between;
    font-size: 12px;
    color: #71717a;
    font-weight: 600;
  }}

  .footer span strong {{
    color: #a1a1aa;
  }}
</style>
</head>
<body>
  <div class="canvas">
    <!-- ROW 1: HEADER -->
    <header class="header">
      <div class="brand">
        <div class="logo-badge">
          <svg width="26" height="26" viewBox="0 0 24 24" fill="none" xmlns="http://www.w3.org/2000/svg">
            <path d="M8 5.25V18.75L19 12L8 5.25Z" fill="#FFFFFF" stroke="#FFFFFF" stroke-width="1.2" stroke-linejoin="round"/>
          </svg>
        </div>
        <div class="title-block">
          <h1>RippersArchiv · Bot Wrapped <span class="year-grad">{html.escape(year_label)}</span></h1>
          <div class="subtitle">Automatische VOD-Archivierung · {html.escape(period_str)} · Basis: {html.escape(mode_label)}</div>
        </div>
      </div>
      <div class="header-pills">
        <div class="pill"><span class="dot"></span>Read-Only Prod Snapshot</div>
        <div class="pill accent">1920 × 1080 · {fmt_int_de(t['vods'])} VODs</div>
      </div>
    </header>

    <!-- ROW 2: HERO KPI STRIP -->
    <section class="kpi-grid">
      <div class="kpi-card hero" style="--kpi-accent: linear-gradient(90deg, #6366f1, #22d3ee);">
        <div class="kpi-top">
          <span class="kpi-label">Gesamtdurchsatz (DL + UL)</span>
          <span class="kpi-badge">Ø {fmt_volume_gb(t['avg_traffic_gb_per_day'], 2, 0)} / Tag</span>
        </div>
        <div class="kpi-value">{fmt_volume_gb(t['traffic_gb'], 1, 1)}</div>
        <div class="kpi-sub">↓ <strong>{fmt_volume_gb(t['dl_gb'], 1, 1)}</strong> Download · ↑ <strong>{fmt_volume_gb(t['ul_gb'], 1, 1)}</strong> Upload</div>
      </div>

      <div class="kpi-card" style="--kpi-accent: linear-gradient(90deg, #22d3ee, #34d399);">
        <div class="kpi-top">
          <span class="kpi-label">Archivierte Videos</span>
          <span class="kpi-badge">Ø {fmt_int_de(t['avg_vods_per_day'])} / Tag</span>
        </div>
        <div class="kpi-value">{fmt_int_de(t['vods'])}</div>
        <div class="kpi-sub"><strong>{fmt_int_de(t['parts'])}</strong> Telegram-Teile · <strong>{fmt_int_de(t['multi_vods'])}</strong> Splits</div>
      </div>

      <div class="kpi-card" style="--kpi-accent: linear-gradient(90deg, #a855f7, #ec4899);">
        <div class="kpi-top">
          <span class="kpi-label">Aktive Streamer</span>
          <span class="kpi-badge">{fmt_int_de(p['active_days'])} aktive Tage</span>
        </div>
        <div class="kpi-value">{fmt_int_de(t['streamers'])}</div>
        <div class="kpi-sub"><strong>{fmt_int_de(t['topics'])}</strong> Forum-Topics · <strong>{t['platforms_count']}</strong> Plattformen</div>
      </div>

      <div class="kpi-card" style="--kpi-accent: linear-gradient(90deg, #f59e0b, #fb7185);">
        <div class="kpi-top">
          <span class="kpi-label">Archivierte Laufzeit</span>
          <span class="kpi-badge">Ø {fmt_int_de(t['avg_duration_min'])} Min / VOD</span>
        </div>
        <div class="kpi-value">{fmt_int_de(t['total_hours'])} h</div>
        <div class="kpi-sub"><strong>{fmt_dec_de(t['total_years'], 2)} Jahre</strong> ({fmt_int_de(t['total_days'])} Tage) Videomaterial</div>
      </div>

      <div class="kpi-card" style="--kpi-accent: linear-gradient(90deg, #10b981, #22d3ee);">
        <div class="kpi-top">
          <span class="kpi-label">Ø Durchsatz (24/7)</span>
          <span class="kpi-badge">Ø {fmt_volume_gb(t['avg_vod_mb'] / 1024.0, 2, 2)} / VOD</span>
        </div>
        <div class="kpi-value">{fmt_dec_de(t['avg_traffic_mbps'], 1)} <span style="font-size:21px;font-weight:700;color:#a1a1aa;">Mbit/s</span></div>
        <div class="kpi-sub">Peak-Monat: <strong>{fmt_dec_de(pm['traffic_mbps'], 1)} Mbit/s</strong> ({html.escape(pm['label'])})</div>
      </div>
    </section>

    <!-- ROW 3: MONTHLY CHART + THROUGHPUT TELEMETRY -->
    <section class="main-grid">
      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Monatlicher Durchsatz &amp; Video-Wachstum</div>
            <div class="card-sub">Gesamttraffic (Download + Upload) in TB sowie archivierte VODs pro Monat</div>
          </div>
          <div class="legend">
            <span class="legend-item"><span class="leg-swatch" style="background:linear-gradient(180deg,#818cf8,#4f46e5);"></span>Traffic (DL + UL)</span>
            <span class="legend-item"><span class="leg-swatch" style="background:linear-gradient(180deg,#22d3ee,#6366f1);"></span>Peak-Monat</span>
            <span class="legend-item"><span class="leg-line"></span>VOD-Anzahl</span>
          </div>
        </div>
        <div class="chart-wrap">
          {monthly_svg}
        </div>
        <div class="chart-callout">
          <span>Rekordmonat: <strong>{html.escape(pm['full_label'])}</strong> mit <strong>{fmt_int_de(pm['count'])} VODs</strong> und <strong>{fmt_volume_gb(pm['traffic_gb'], 2, 1)}</strong> Gesamttraffic ({fmt_volume_gb(pm['dl_gb'], 2, 1)} archiviert)</span>
          <span class="callout-pill">Q4-Anteil: {fmt_dec_de(q4['pct'], 1)}% ({fmt_int_de(q4['vods'])} VODs · {fmt_volume_gb(q4['dl_gb'], 1, 0)})</span>
        </div>
      </div>

      <div class="card">
        <div class="card-head">
          <div>
            <div class="card-title">Download, Upload &amp; Durchsatz</div>
            <div class="card-sub">Pipeline-Volumen &amp; effektive Bandbreite (1 TB = 1.024 GB)</div>
          </div>
        </div>

        <div class="io-grid">
          <div class="io-box dl">
            <div class="io-head">↓ Download (Quellen)</div>
            <div class="io-val">{fmt_volume_gb(t['dl_gb'], 2, 1)}</div>
            <div class="io-meta">Ø {fmt_dec_de(t['avg_dl_mbps'], 1)} Mbit/s · {fmt_volume_gb(t['avg_dl_gb_per_day'], 2, 1)}/Tag</div>
          </div>
          <div class="io-box ul">
            <div class="io-head">↑ Upload (Telegram)</div>
            <div class="io-val">{fmt_volume_gb(t['ul_gb'], 2, 1)}</div>
            <div class="io-meta">Ø {fmt_dec_de(t['avg_ul_mbps'], 1)} Mbit/s · {fmt_int_de(t['parts'])} Dateien</div>
          </div>
        </div>

        <div class="tp-list">
          {throughput_html}
        </div>

        <div class="weekday-block">
          <div class="weekday-title">
            <span>Aktivität nach Wochentag (VODs)</span>
            <span style="color:#67e8f9;">{html.escape(peak_wd_str)}</span>
          </div>
          {weekday_svg}
        </div>
      </div>
    </section>

    <!-- ROW 4: LEADERBOARDS + PLATFORMS & RECORDS -->
    <section class="bottom-grid">
      <div class="card">
        <div class="card-head" style="margin-bottom:10px;">
          <div class="card-title">Top 5 Streamer · Volumen</div>
          <div class="card-sub">Archivierte Größe</div>
        </div>
        <div class="lb-list">
          {lb_size_html}
        </div>
      </div>

      <div class="card">
        <div class="card-head" style="margin-bottom:10px;">
          <div class="card-title">Top 5 Streamer · Videos</div>
          <div class="card-sub">Meiste VODs</div>
        </div>
        <div class="lb-list">
          {lb_count_html}
        </div>
      </div>

      <div class="card">
        <div class="card-head" style="margin-bottom:10px;">
          <div class="card-title">Plattformen &amp; Rekorde {html.escape(year_label)}</div>
          <div class="card-sub">{t['platforms_count']} Plattformen</div>
        </div>

        <div class="plat-bar">{seg_html}</div>
        <div class="plat-chips">{plat_chips_html}</div>

        <div class="records-grid">
          <div class="rec-tile">
            <div class="rec-k">Größtes Video</div>
            <div class="rec-v">{fmt_volume_gb(largest['size_gb'], 2, 1)}</div>
            <div class="rec-s">{html.escape(_truncate(largest['streamer'], 16))} · {largest['parts']} Teile</div>
          </div>
          <div class="rec-tile">
            <div class="rec-k">Längster Stream</div>
            <div class="rec-v">{fmt_duration_hm(longest['duration_sec'])}</div>
            <div class="rec-s">{html.escape(_truncate(longest['streamer'], 16))} · {fmt_volume_gb(longest['size_gb'], 1, 1)}</div>
          </div>
          <div class="rec-tile">
            <div class="rec-k">Volumen-Rekordtag</div>
            <div class="rec-v">{fmt_volume_gb(pdv['traffic_gb'], 2, 1)}</div>
            <div class="rec-s">{fmt_date_de(pdv['date'])} · {fmt_volume_gb(pdv['dl_gb'], 1, 0)} archiviert</div>
          </div>
          <div class="rec-tile">
            <div class="rec-k">Video-Rekordtag</div>
            <div class="rec-v">{fmt_int_de(pdc['count'])} VODs</div>
            <div class="rec-s">{fmt_date_de(pdc['date'])} · {fmt_volume_gb(pdc['dl_gb'], 1, 0)} archiviert</div>
          </div>
        </div>
      </div>
    </section>

    <!-- ROW 5: FOOTER -->
    <footer class="footer">
      <span>Datenquelle: <strong>{html.escape(source_badge)}</strong> (read-only) · Erstellt: <strong>{html.escape(stats['generated_at'])}</strong></span>
      <span>RippersArchiv · <strong>search.positronium.dev</strong></span>
    </footer>
  </div>
</body>
</html>
"""


# ----------------------------------------------------------- Headless Renderer


def find_chromium_binary(explicit: str = "") -> str | None:
    if explicit:
        path = shutil.which(explicit) or explicit
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
        raise FileNotFoundError(f"Angegebenes Browser-Binary nicht gefunden/ausfuehrbar: {explicit}")

    for name in ("chromium", "chromium-browser", "google-chrome", "google-chrome-stable", "msedge"):
        found = shutil.which(name)
        if found:
            return found

    # Playwright-Cache durchsuchen (bevorzugt vollstaendiges chromium, sonst headless_shell)
    home = os.path.expanduser("~")
    patterns = [
        os.path.join(home, ".cache", "ms-playwright", "chromium-*", "chrome-linux*", "chrome"),
        os.path.join(home, ".cache", "ms-playwright", "chromium_headless_shell-*", "chrome-headless-shell-linux*", "chrome-headless-shell"),
        os.path.join(home, ".cache", "ms-playwright", "chromium-*", "chrome-mac*", "Chromium.app", "Contents", "MacOS", "Chromium"),
    ]
    for pattern in patterns:
        matches = sorted(glob.glob(pattern), reverse=True)
        for candidate in matches:
            if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
                return candidate
    return None


def render_html_to_png(
    html_content: str,
    output_png: Path,
    *,
    width: int = 1920,
    height: int = 1080,
    browser_path: str = "",
) -> None:
    binary = find_chromium_binary(browser_path)
    if not binary:
        raise RuntimeError(
            "Kein Chromium/Chrome-Binary gefunden. Bitte Chromium installieren oder --browser / --html-out angeben."
        )

    output_png = output_png.resolve()
    output_png.parent.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="wrapped_render_") as tmp_dir:
        html_file = Path(tmp_dir) / "wrapped.html"
        html_file.write_text(html_content, encoding="utf-8")

        is_headless_shell = "headless-shell" in os.path.basename(binary)
        headless_flag = "--headless" if is_headless_shell else "--headless=new"
        cmd = [
            binary,
            headless_flag,
            "--no-sandbox",
            "--disable-gpu",
            "--disable-dev-shm-usage",
            "--hide-scrollbars",
            f"--window-size={width},{height}",
            "--force-device-scale-factor=1",
            "--default-background-color=08090eff",
            "--virtual-time-budget=2000",
            f"--screenshot={output_png}",
            html_file.as_uri(),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=45)
        if proc.returncode != 0 or not output_png.is_file() or output_png.stat().st_size == 0:
            raise RuntimeError(
                f"Chromium-Render fehlgeschlagen (rc={proc.returncode}): {(proc.stderr or proc.stdout).strip()[:400]}"
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Liest RippersArchiv-Prod-Stats (read-only) und erstellt eine Full-HD Wrapped-Grafik."
    )
    parser.add_argument(
        "--year",
        default="2026",
        help="Auswertungsjahr (z. B. 2026) oder 'all' fuer das gesamte Archiv (Standard: 2026)",
    )
    parser.add_argument(
        "--date-mode",
        choices=("uploaded", "recorded"),
        default="uploaded",
        help="Datumsbasis fuer die Jahreszuordnung (Standard: uploaded)",
    )
    parser.add_argument(
        "--api-url",
        default=DEFAULT_API_URL,
        help=f"Basis-URL der Read-Only topic-search-API (Standard: {DEFAULT_API_URL})",
    )
    parser.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Optional: Lokaler Pfad zu state.db (wird strikt read-only geoeffnet statt HTTP-API)",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path("wrapped_2026.png"),
        help="Ausgabepfad fuer das Full-HD-PNG (Standard: wrapped_2026.png)",
    )
    parser.add_argument(
        "--html-out",
        type=Path,
        default=None,
        help="Optional: Eigenstaendiges HTML zusaetzlich speichern",
    )
    parser.add_argument(
        "--json-out",
        type=Path,
        default=None,
        help="Optional: Aggregierte Kennzahlen als JSON speichern",
    )
    parser.add_argument(
        "--from-json",
        type=Path,
        default=None,
        help="Optional: Bereits exportierte JSON-Kennzahlen erneut rendern (ohne Prod-Abfrage)",
    )
    parser.add_argument(
        "--browser",
        default="",
        help="Optional: Expliziter Pfad zu Chromium/Chrome fuer den PNG-Export",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=0.15,
        help="Pause in Sekunden zwischen Monatsabfragen an die API (Standard: 0.15)",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="Weniger Fortschrittsausgaben auf stderr",
    )
    args = parser.parse_args(argv)
    verbose = not args.quiet

    if args.from_json:
        stats = json.loads(args.from_json.read_text(encoding="utf-8"))
    else:
        if args.db is not None:
            records, meta = load_records_from_sqlite(
                args.db, year=args.year, date_mode=args.date_mode, verbose=verbose
            )
        else:
            records, meta = load_records_from_api(
                args.api_url,
                year=args.year,
                date_mode=args.date_mode,
                delay=args.delay,
                verbose=verbose,
            )
        stats = aggregate_stats(records, year=args.year, date_mode=args.date_mode, source_meta=meta)

    if args.json_out:
        args.json_out.parent.mkdir(parents=True, exist_ok=True)
        args.json_out.write_text(json.dumps(stats, indent=2, ensure_ascii=False), encoding="utf-8")

    html_doc = render_wrapped_html(stats)
    if args.html_out:
        args.html_out.parent.mkdir(parents=True, exist_ok=True)
        args.html_out.write_text(html_doc, encoding="utf-8")

    render_html_to_png(html_doc, args.output, width=1920, height=1080, browser_path=args.browser)

    t = stats["totals"]
    if verbose:
        print(
            f"[OK] Grafik erstellt: {args.output.resolve()} "
            f"({fmt_int_de(t['vods'])} VODs, {fmt_int_de(t['streamers'])} Streamer, "
            f"{fmt_volume_gb(t['traffic_gb'], 2, 1)} Durchsatz)",
            file=sys.stderr,
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
