import asyncio
import csv
import gzip
import hashlib
import html
import io
import json
import logging
import os
import re
import sqlite3
import time
from collections import Counter, OrderedDict
from collections.abc import Iterable
from datetime import date, datetime, timezone
from email.utils import format_datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlencode
from xml.sax.saxutils import escape as xml_escape

from aiohttp import web

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
)
logger = logging.getLogger("topic_search")

PORT = int(os.getenv("PORT", "8081"))
PUBLIC_SEARCH_URL = os.getenv("PUBLIC_SEARCH_URL", "https://02njtne.cserverhost.cloud/search").strip().rstrip("/")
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
    value = str(text or "")
    # Keep existing keys in saved links, including names with umlauts.
    key = re.sub(r"[^a-zA-Z0-9]", "", value)
    return (key or "".join(c for c in value if c.isalnum())).lower()


def build_topic_url(topic_id: int) -> str:
    if CHANNEL_USERNAME:
        return f"https://t.me/{CHANNEL_USERNAME}/{topic_id}"
    chat_num = FORUM_CHAT_ID[4:] if FORUM_CHAT_ID.startswith("-100") else FORUM_CHAT_ID.lstrip("-")
    return f"https://t.me/c/{chat_num}/{topic_id}"


def build_vod_url(topic_id: int, message_id: int) -> str:
    return f"{build_topic_url(topic_id)}/{message_id}"


def _pick_display_name(aliases: list[str]) -> str:
    # Keep fallback ranking in sync with topic_routes.choose_topic_display_name.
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


def _iso_to_date_str(value: str) -> str:
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        if len(text) >= 10 and text[4] == "-" and text[7] == "-":
            return date.fromisoformat(text[:10]).isoformat()
        return datetime.fromisoformat(text.replace("Z", "+00:00")).strftime("%Y-%m-%d")
    except Exception:
        return ""


_QUERY_TOKEN_RE = re.compile(
    r'(-?"[^"]+"|-?(?:streamer|platform|plat|source|src):(?:"[^"]+"|\S+)|parts(?:>=|>|<=|<|=|:)\d+|-\S+|\S+)',
    re.IGNORECASE,
)
_SOURCE_ALIASES = {
    "sr": "streamrecorder",
    "streamrecorder": "streamrecorder",
    "rss": "rss",
    "legacy": "legacy",
    "manual": "manual",
    "manuell": "manual",
}


def _parse_search_query(raw_query: str) -> dict[str, Any]:
    """Parst erweiterte Suchoperatoren: \"Phrase\", -Ausschluss, streamer:, platform:, -platform:, source:, parts>N."""
    fts_terms: list[str] = []
    phrases: list[str] = []
    excludes: list[str] = []
    streamer = ""
    platforms: set[str] = set()
    excluded_platforms: set[str] = set()
    source = ""
    min_parts = 0
    max_parts: int | None = None

    for tok in _QUERY_TOKEN_RE.findall(str(raw_query or "")):
        low = tok.lower()
        if low.startswith('-"') and tok.endswith('"') and len(tok) > 3:
            val = tok[2:-1].strip().lower()
            if val:
                excludes.append(val)
            continue
        if tok.startswith('"') and tok.endswith('"') and len(tok) > 2:
            val = tok[1:-1].strip().lower()
            if val:
                phrases.append(val)
                words = re.findall(r"\w+", val)
                fts_terms.extend(words[:6])
            continue
        m_parts = re.fullmatch(r"parts(>=|>|<=|<|=|:)(\d+)", low)
        if m_parts:
            op, number = m_parts.groups()
            count = int(number)
            if op in (">", ">=", "=", ":"):
                min_parts = max(min_parts, count + 1 if op == ">" else count)
            if op in ("<", "<=", "=", ":"):
                upper = count - 1 if op == "<" else count
                max_parts = upper if max_parts is None else min(max_parts, upper)
            continue
        if ":" in tok and tok.startswith("-"):
            key, val = tok[1:].split(":", 1)
            k = key.lower()
            v = val.strip().strip('"').strip()
            if k in ("platform", "plat") and v:
                for p in v.split(","):
                    pc = p.strip().lower()
                    if pc:
                        excluded_platforms.add(pc)
                continue
        if ":" in tok and not tok.startswith("-"):
            key, val = tok.split(":", 1)
            k = key.lower()
            v = val.strip().strip('"').strip()
            if k == "streamer" and v:
                streamer = v
                continue
            if k in ("platform", "plat") and v:
                for p in v.split(","):
                    pc = p.strip().lower()
                    if pc:
                        platforms.add(pc)
                continue
            if k in ("source", "src") and v:
                source = _SOURCE_ALIASES.get(v.lower(), v.lower())
                continue
        if tok.startswith("-") and len(tok) > 1:
            cleaned = tok[1:].strip().lower()
            if cleaned:
                excludes.append(cleaned)
            continue
        words = re.findall(r"\w+", tok)
        fts_terms.extend(words)

    return {
        "fts_terms": fts_terms[:10],
        "phrases": phrases,
        "excludes": excludes,
        "streamer": streamer,
        "platforms": platforms,
        "excluded_platforms": excluded_platforms,
        "source": source,
        "min_parts": min_parts,
        "max_parts": max_parts,
    }


def _build_fts_query(raw_query: str) -> str:
    """Baut eine sichere FTS5-MATCH-Query (Praefixsuche, kein Syntax-Injection-Risiko)."""
    parsed = _parse_search_query(raw_query)
    parts: list[str] = []
    for phrase in parsed["phrases"][:4]:
        p_words = re.findall(r"\w+", phrase)
        if p_words:
            parts.append('"' + " ".join(p_words) + '"')
    phrase_words = {
        w.lower()
        for ph in parsed["phrases"]
        for w in re.findall(r"\w+", ph)
    }
    for tok in parsed["fts_terms"]:
        if tok.lower() not in phrase_words:
            parts.append(f'"{tok}"*')
    return " AND ".join(parts[:10])


def _item_search_blob(item: dict[str, Any]) -> str:
    return (
        f"{item.get('title', '')} {item.get('streamer', '')} "
        f"{item.get('topic_name', '')} {item.get('topic_display_name', '')} "
        f"{item.get('platform', '')} {item.get('source', '')} "
        f"{' '.join(item.get('aliases') or [])}"
    ).lower()


def _matches_streamer(item: dict[str, Any], streamer: str) -> bool:
    if streamer.isdecimal() and str(item.get("topic_id") or 0) == (streamer.lstrip("0") or "0"):
        return True
    key = normalize_key(streamer)
    if key and item.get("streamer_key") == key:
        return True
    names = [item.get("streamer") or "", *item.get("aliases", [])]
    return any(normalize_key(name) == key for name in names) if key else streamer in names


def _near_name(a: str, b: str, edits: int) -> bool:
    """Bounded insertions, deletions, substitutions and adjacent transpositions."""
    if abs(len(a) - len(b)) > edits:
        return False
    if not edits:
        return a == b
    for i, (left, right) in enumerate(zip(a, b)):
        if left == right:
            continue
        a, b = a[i:], b[i:]
        return (
            _near_name(a[1:], b[1:], edits - 1)
            or _near_name(a[1:], b, edits - 1)
            or _near_name(a, b[1:], edits - 1)
            or (a[:2] == b[:2][::-1] and _near_name(a[2:], b[2:], edits - 1))
        )
    return True


def _similar_streamers(query: str, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    # Never reinterpret explicit operators, exclusions, quoted phrases or numeric IDs.
    key = normalize_key(query)
    if not 4 <= len(key) <= 48 or key.isdecimal():
        return []
    if not re.fullmatch(r"@?[\w. -]+", query) or re.search(r"(?:^|\s)-", query):
        return []
    choices = [(row, [normalize_key(s) for s in [row["name"], *row["aliases"]]]) for row in rows]
    for distance in ((1, 2) if len(key) >= 8 else (1,)):
        matches = [row for row, names in choices if any(_near_name(key, name, distance) for name in names)]
        if matches:
            return matches
    return []


def _effective_date(item: dict[str, Any], date_mode: str = "recorded") -> str:
    if date_mode == "uploaded":
        return str(item.get("date_up") or item.get("date_rec") or item.get("date_ymd") or "")
    return str(item.get("date_rec") or item.get("date_up") or item.get("date_ymd") or "")


def _effective_month(item: dict[str, Any], date_mode: str = "recorded") -> str:
    d = _effective_date(item, date_mode)
    return d[:7] if len(d) >= 7 else ""


def _csv_safe(val: Any) -> str:
    text = str(val if val is not None else "")
    if text and text[0] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + text
    return text


def _format_rfc822(iso_str: str) -> str:
    if not iso_str:
        return ""
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return format_datetime(dt)
    except Exception:
        return ""


_MONTH_LABELS = {
    "01": "Jan", "02": "Feb", "03": "Mär", "04": "Apr",
    "05": "Mai", "06": "Jun", "07": "Jul", "08": "Aug",
    "09": "Sep", "10": "Okt", "11": "Nov", "12": "Dez",
}


def _parse_duration_sec(raw: Any) -> float:
    if raw is None or raw == "" or str(raw).strip().upper() == "N/A":
        return 0.0
    if isinstance(raw, (int, float)):
        return float(raw) if raw > 0 else 0.0
    text = str(raw).strip().lower()
    if text.isdigit():
        return float(text)
    if ":" in text:
        parts = text.split(":")
        try:
            nums = [float(p) for p in parts]
        except ValueError:
            return 0.0
        if len(nums) == 3:
            return nums[0] * 3600 + nums[1] * 60 + nums[2]
        if len(nums) == 2:
            return nums[0] * 60 + nums[1]
    return 0.0


def _build_part_urls(tid: int, primary_mid: int, mids: list[Any], direct_url: str) -> list[str]:
    clean_mids = [int(m) for m in (mids or []) if isinstance(m, int) or (isinstance(m, str) and m.isdigit())]
    if not clean_mids:
        clean_mids = [primary_mid]
    if direct_url:
        base_match = re.match(r"^(https://t\.me/(?:c/\d+|[^/]+))/\d+$", direct_url.strip())
        if base_match:
            prefix = base_match.group(1)
            return [f"{prefix}/{m}" for m in clean_mids]
        return [direct_url]
    if tid > 0:
        return [build_vod_url(tid, m) for m in clean_mids]
    return []


def _enrich_vod(item: dict[str, Any], topic_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    meta = topic_meta or {}
    rec_date = _iso_to_date_str(item.get("recorded_at") or "")
    fin_date = _iso_to_date_str(item.get("finished_at") or "")
    eff_date = rec_date or fin_date
    try:
        sz = float(item["size_mb"]) if item.get("size_mb") not in (None, "", "N/A") else 0.0
    except (TypeError, ValueError):
        sz = 0.0
    src = str(item.get("source") or "").strip().lower()
    plat = str(item.get("platform") or "").strip().lower()
    streamer = str(item.get("streamer") or meta.get("display_name") or "").strip()
    tid = int(item.get("topic_id") or 0)
    topic_display = str(meta.get("display_name") or item.get("topic_name") or "").strip() if tid > 0 else ""
    topic_name = topic_display or str(item.get("topic_name") or streamer).strip()
    item["platform"] = plat
    item["source"] = src
    item["streamer"] = streamer
    item["streamer_key"] = normalize_key(topic_name or streamer)
    item["streamer_id"] = f"topic:{tid}" if tid > 0 else ""
    if tid <= 0 and item["streamer_key"]:
        item["streamer_id"] = "user:" + item["streamer_key"]
    item["topic_name"] = topic_name
    item["topic_display_name"] = topic_display
    item["aliases"] = list(meta.get("aliases") or [])
    item["date_rec"] = rec_date
    item["date_up"] = fin_date
    item["date_ymd"] = eff_date
    item["month"] = eff_date[:7] if len(eff_date) >= 7 else ""
    item["month_rec"] = rec_date[:7] if len(rec_date) >= 7 else ""
    item["month_up"] = fin_date[:7] if len(fin_date) >= 7 else ""
    item["duration_sec"] = _parse_duration_sec(item.get("duration"))
    item["size_mb_num"] = sz
    item["size_mb"] = round(sz, 1) if sz > 0 else None
    item["is_forum"] = not bool(item.get("direct_url")) and int(item.get("topic_id") or 0) > 0
    return item


def build_rss_xml(
    *,
    title: str,
    link: str,
    description: str,
    items: list[dict[str, Any]],
) -> str:
    """Erzeugt einen validen RSS-2.0-XML-Feed fuer ein Topic oder die neuesten Uploads."""
    xml_items: list[str] = []
    for item in items:
        item_title = xml_escape(str(item.get("title") or "VOD"))
        item_url = xml_escape(str(item.get("url") or link))
        meta_parts: list[str] = []
        if item.get("streamer"):
            meta_parts.append(str(item["streamer"]))
        if item.get("platform"):
            meta_parts.append(str(item["platform"]))
        if item.get("duration") and str(item["duration"]).upper() != "N/A":
            meta_parts.append(str(item["duration"]))
        if item.get("size_mb"):
            meta_parts.append(f"{item['size_mb']} MB")
        if item.get("parts") and int(item["parts"]) > 1:
            meta_parts.append(f"{item['parts']} Teile")
        item_desc = xml_escape(" · ".join(meta_parts) or "Archiviertes VOD")
        pub_raw = item.get("recorded_at") or item.get("finished_at") or ""
        pub_rfc = _format_rfc822(pub_raw)
        pub_tag = f"\n      <pubDate>{xml_escape(pub_rfc)}</pubDate>" if pub_rfc else ""
        guid_val = xml_escape(str(item.get("url") or f"{item.get('topic_id')}:{item.get('message_id')}"))
        xml_items.append(
            f"""    <item>
      <title>{item_title}</title>
      <link>{item_url}</link>
      <guid isPermaLink="true">{guid_val}</guid>
      <description>{item_desc}</description>{pub_tag}
    </item>"""
        )
    joined_items = "\n".join(xml_items)
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0">\n'
        "  <channel>\n"
        f"    <title>{xml_escape(title)}</title>\n"
        f"    <link>{xml_escape(link)}</link>\n"
        f"    <description>{xml_escape(description)}</description>\n"
        f"{joined_items}\n"
        "  </channel>\n"
        "</rss>\n"
    )


class SearchIndex:
    _VOD_CACHE_MAX = 128

    def __init__(self) -> None:
        self._directories: dict[str, dict[str, dict[str, Any]]] = {}
        self._stats_cache: dict[str, dict[str, Any]] = {}
        self._unmapped_cache: dict[int, dict[str, Any]] = {}
        self._vod_query_cache: OrderedDict[tuple[Any, ...], dict[str, Any]] = OrderedDict()
        self._topics_mtime: float | None = None
        self._index_mtime: float | None = None
        self._jobs_mtime: float | None = None
        self._db_sig: tuple[float, float] | None = None
        self._db_search_rev: str | None = None
        self._topics: dict[int, dict[str, Any]] = {}
        self._topic_redirects: dict[int, int] = {}
        self._vods_by_topic: dict[int, list[dict[str, Any]]] = {}
        self._all_vods: list[dict[str, Any]] = []
        self._job_vods: list[dict[str, Any]] = []
        self._vods_by_id: dict[tuple[int, int], dict[str, Any]] = {}
        self._platforms: list[str] = []
        self._archive_summary: dict[str, Any] = {}
        self._fts_available: bool = False
        self._total_indexed_vods: int = 0
        self._source: str = "files"

    def _clear_snapshot_caches(self) -> None:
        self._directories.clear()
        self._stats_cache.clear()
        self._unmapped_cache.clear()
        self._vod_query_cache.clear()

    def revision_token(self) -> str:
        rev = self._db_search_rev or self._db_sig or (self._topics_mtime, self._index_mtime, self._jobs_mtime)
        raw = f"{self._source}:{rev}:{self._total_indexed_vods}:{len(self._topics)}:{len(self._topic_redirects)}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:12]

    def resolve_topic_id(self, topic_id: int) -> int:
        tid = int(topic_id or 0)
        if tid <= 0 or not self._topic_redirects:
            return tid
        seen: set[int] = set()
        while tid in self._topic_redirects and tid not in seen:
            seen.add(tid)
            tid = self._topic_redirects[tid]
        return tid

    def resolve_identity(self, identity: str) -> tuple[str, dict[str, Any] | None]:
        raw = str(identity or "").strip()
        if raw.startswith("topic:") and raw[6:].isdigit():
            old_tid = int(raw[6:])
            new_tid = self.resolve_topic_id(old_tid)
            if new_tid != old_tid:
                target_topic = self._topics.get(new_tid)
                target_name = target_topic["display_name"] if target_topic else f"Topic #{new_tid}"
                return f"topic:{new_tid}", {
                    "from": raw,
                    "to": f"topic:{new_tid}",
                    "from_topic_id": old_tid,
                    "to_topic_id": new_tid,
                    "target_name": target_name,
                }
        return raw, None

    def redirects_payload(self) -> dict[str, int]:
        if not self._topic_redirects:
            return {}
        return {str(src): self.resolve_topic_id(src) for src in sorted(self._topic_redirects)}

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
            if db_sig == self._db_sig and self._source == "sqlite":
                return
            if db_sig != self._db_sig:
                if self._load_from_sqlite(STATE_DB_FILE):
                    self._db_sig = db_sig
                    self._source = "sqlite"
                    return
                if self._source == "sqlite":
                    # Vorhandenen SQLite-Snapshot bei transientem Lesefehler behalten
                    return
        t_mtime = self._file_mtime(TOPICS_CACHE_FILE)
        topics_changed = self._source != "files" or t_mtime != self._topics_mtime
        self._source = "files"
        self._db_sig = self._db_search_rev = None
        if topics_changed:
            self._load_topics()
            self._topics_mtime = t_mtime

        i_mtime = self._file_mtime(VOD_INDEX_FILE)
        j_mtime = self._file_mtime(JOBS_FILE)
        if topics_changed or i_mtime != self._index_mtime or j_mtime != self._jobs_mtime:
            self._load_vods()
            self._index_mtime = i_mtime
            self._jobs_mtime = j_mtime

    def _build_topics_map(
        self,
        chat_map: dict[str, Any],
        topic_titles: dict[int, str] | None = None,
    ) -> dict[int, dict[str, Any]]:
        grouped: dict[int, list[str]] = {}
        for alias, tid in chat_map.items():
            if isinstance(tid, int) and not isinstance(tid, bool) and tid > 0:
                grouped.setdefault(tid, []).append(str(alias).strip())

        titles_map = topic_titles or {}
        for tid in titles_map:
            if tid > 0 and tid not in grouped:
                grouped[tid] = []

        topics: dict[int, dict[str, Any]] = {}
        for tid, aliases in grouped.items():
            unique_aliases = list(dict.fromkeys(a for a in aliases if a))
            real_title = str(titles_map.get(tid) or "").strip()
            if not unique_aliases and not real_title:
                continue
            display_name = real_title or _pick_display_name(unique_aliases)
            norm_list = [(a.lower(), normalize_key(a)) for a in unique_aliases]
            if real_title and (real_title.lower(), normalize_key(real_title)) not in norm_list:
                norm_list.insert(0, (real_title.lower(), normalize_key(real_title)))
            topics[tid] = {
                "topic_id": tid,
                "display_name": display_name,
                "topic_title": real_title,
                "aliases": _clean_display_aliases(display_name, unique_aliases),
                "norm_aliases": norm_list,
                "topic_url": build_topic_url(tid),
            }
        return topics

    def _load_from_sqlite(self, db_path: str) -> bool:
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row

            # Schneller Revisions-Check: ueberspringt Full-Reload bei nicht-suchrelevanten Writes
            # (z. B. Sessions oder RSS-State in derselben state.db).
            search_rev: str | None = None
            try:
                rev_row = conn.execute(
                    "SELECT value FROM schema_meta WHERE key = 'search_rev'"
                ).fetchone()
                if rev_row is not None:
                    search_rev = str(rev_row["value"])
            except sqlite3.OperationalError:
                search_rev = None

            if (
                self._source == "sqlite"
                and search_rev is not None
                and search_rev == self._db_search_rev
            ):
                return True

            # 1. Topics
            topic_rows = conn.execute(
                "SELECT chat_id, alias, topic_id FROM topics"
            ).fetchall()
            by_chat: dict[str, dict[str, int]] = {}
            for row in topic_rows:
                by_chat.setdefault(str(row["chat_id"]), {})[str(row["alias"])] = int(row["topic_id"])
            chat_map = by_chat.get(FORUM_CHAT_ID)
            chosen_chat = FORUM_CHAT_ID
            if not chat_map and by_chat:
                chosen_chat, chat_map = next(iter(by_chat.items()))

            # Optionale echte Telegram-Topic-Titel aus topic_meta
            topic_titles: dict[int, str] = {}
            has_meta = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_meta'"
            ).fetchone()
            if has_meta:
                meta_rows = conn.execute(
                    "SELECT chat_id, topic_id, title FROM topic_meta"
                ).fetchall()
                by_chat_titles: dict[str, dict[int, str]] = {}
                for mr in meta_rows:
                    t_val = str(mr["title"] or "").strip()
                    if t_val and int(mr["topic_id"]) > 0:
                        by_chat_titles.setdefault(str(mr["chat_id"]), {})[int(mr["topic_id"])] = t_val
                topic_titles = by_chat_titles.get(chosen_chat) or (
                    next(iter(by_chat_titles.values())) if by_chat_titles else {}
                )

            topics = self._build_topics_map(chat_map or {}, topic_titles=topic_titles)

            # Optionale Topic-Redirects nach Topic-Merge (Issue #18)
            topic_redirects: dict[int, int] = {}
            has_redirects = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='topic_redirects'"
            ).fetchone()
            if has_redirects:
                redir_rows = conn.execute(
                    "SELECT chat_id, source_topic_id, target_topic_id FROM topic_redirects"
                ).fetchall()
                by_chat_redir: dict[str, dict[int, int]] = {}
                for rr in redir_rows:
                    src = int(rr["source_topic_id"])
                    dst = int(rr["target_topic_id"])
                    if src > 0 and dst > 0 and src != dst:
                        by_chat_redir.setdefault(str(rr["chat_id"]), {})[src] = dst
                topic_redirects = by_chat_redir.get(chosen_chat) or (
                    next(iter(by_chat_redir.values())) if by_chat_redir else {}
                )

            # 2. VODs (vod_index + laufende/noch nicht abgeschlossene jobs)
            by_topic: dict[int, dict[int, dict[str, Any]]] = {}
            unmapped_vods: dict[int, dict[str, Any]] = {}
            job_vods: list[dict[str, Any]] = []

            def add_entry(topic_id: int, message_id: int, item: dict[str, Any], *, from_job: bool = False) -> None:
                if message_id <= 0:
                    return
                bucket = by_topic.setdefault(topic_id, {}) if topic_id > 0 else unmapped_vods
                if from_job:
                    # Only jobs missing from vod_index need a separate text search.
                    if message_id in bucket:
                        return
                    job_vods.append(item)
                bucket[message_id] = item

            for row in conn.execute("SELECT * FROM vod_index").fetchall():
                tid = int(row["topic_id"])
                mid = int(row["message_id"])
                try:
                    mids = json.loads(row["message_ids_json"] or "[]")
                except json.JSONDecodeError:
                    mids = []
                topic_meta = topics.get(tid) or {}
                direct_url = (row["direct_url"] if "direct_url" in row.keys() else "") or ""
                source_val = (row["source"] if "source" in row.keys() else "") or ""
                vod_url = direct_url or build_vod_url(tid, mid)
                add_entry(
                    tid,
                    mid,
                    _enrich_vod({
                        "topic_id": tid,
                        "topic_name": topic_meta.get("display_name") or row["topic_name"] or (row["streamer"] or ""),
                        "topic_url": build_topic_url(tid) if tid > 0 else vod_url,
                        "message_id": mid,
                        "url": vod_url,
                        "direct_url": direct_url,
                        "part_urls": _build_part_urls(tid, mid, mids, direct_url),
                        "title": row["title"] or "VOD",
                        "streamer": row["streamer"] or topic_meta.get("display_name") or "",
                        "platform": row["platform"] or "",
                        "duration": row["duration"] or "",
                        "size_mb": row["size_mb"],
                        "recorded_at": row["recorded_at"] or "",
                        "finished_at": row["finished_at"] or "",
                        "source": source_val,
                        "parts": len(mids) or 1,
                    }, topic_meta),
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
                    topic_meta = topics.get(tid) or {}
                    add_entry(
                        tid,
                        mid,
                        _enrich_vod({
                            "topic_id": tid,
                            "topic_name": topic_meta.get("display_name") or payload.get("streamer") or "",
                            "topic_url": build_topic_url(tid),
                            "message_id": mid,
                            "url": build_vod_url(tid, mid),
                            "direct_url": "",
                            "part_urls": _build_part_urls(tid, mid, mids, ""),
                            "title": payload.get("title") or "VOD",
                            "streamer": payload.get("streamer") or "",
                            "platform": payload.get("platform") or "",
                            "duration": payload.get("duration") or "",
                            "size_mb": payload.get("filesize_mb"),
                            "recorded_at": payload.get("recorded_at") or "",
                            "finished_at": row["updated_at"] or row["created_at"] or "",
                            "source": payload.get("source") or "streamrecorder",
                            "parts": len(mids),
                        }, topic_meta),
                        from_job=True,
                    )

            # Pruefen, ob FTS5-Tabelle existiert (read-only)
            fts_row = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='vod_index_fts'"
            ).fetchone()
            fts_available = fts_row is not None

            sorted_by_topic: dict[int, list[dict[str, Any]]] = {}
            all_vods: list[dict[str, Any]] = []
            platforms_set: set[str] = set()
            total = 0
            for tid, items_map in by_topic.items():
                items = sorted(
                    items_map.values(),
                    key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                    reverse=True,
                )
                sorted_by_topic[tid] = items
                all_vods.extend(items)
                for it in items:
                    plat = str(it.get("platform") or "").strip().lower()
                    if plat:
                        platforms_set.add(plat)
                total += len(items)

            all_vods.extend(unmapped_vods.values())
            for it in unmapped_vods.values():
                plat = str(it.get("platform") or "").strip().lower()
                if plat:
                    platforms_set.add(plat)
            total += len(unmapped_vods)

            all_vods.sort(
                key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                reverse=True,
            )

            # Atomarer Swap der fertigen Snapshots im Speicher.
            self._clear_snapshot_caches()
            self._topics = topics
            self._topic_redirects = topic_redirects
            self._vods_by_topic = sorted_by_topic
            self._all_vods = all_vods
            self._job_vods = job_vods
            self._vods_by_id = {(int(v["topic_id"]), int(v["message_id"])): v for v in all_vods}
            self._platforms = sorted(platforms_set)
            self._archive_summary = self._compute_archive_summary(all_vods, topics)
            self._fts_available = fts_available
            self._total_indexed_vods = total
            logger.info(
                "SQLite-Index aktualisiert: %d Topics, %d VODs (FTS5=%s).",
                len(topics),
                total,
                fts_available,
            )
            self._db_search_rev = search_rev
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
        self._clear_snapshot_caches()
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
                                    "source": str(row.get("source") or "").strip().lower(),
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
                                    "source": str(payload.get("source") or "").strip().lower(),
                                    "parts": len(mids),
                                },
                            )
            except Exception as exc:
                logger.warning("Konnte jobs.json nicht lesen: %s", exc)

        sorted_by_topic: dict[int, list[dict[str, Any]]] = {}
        all_vods: list[dict[str, Any]] = []
        platforms_set: set[str] = set()
        total = 0
        for tid, items_map in by_topic.items():
            topic_meta = self._topics.get(tid) or {}
            enriched: list[dict[str, Any]] = []
            for item in items_map.values():
                entry = dict(item)
                entry.setdefault("topic_id", tid)
                entry.setdefault("topic_name", topic_meta.get("display_name") or entry.get("streamer") or "")
                entry.setdefault("topic_url", build_topic_url(tid))
                entry.setdefault("part_urls", [entry.get("url") or build_vod_url(tid, int(entry["message_id"]))])
                _enrich_vod(entry, topic_meta)
                enriched.append(entry)
                plat = str(entry.get("platform") or "").strip().lower()
                if plat:
                    platforms_set.add(plat)
            items = sorted(
                enriched,
                key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                reverse=True,
            )
            sorted_by_topic[tid] = items
            all_vods.extend(items)
            total += len(items)

        all_vods.sort(
            key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
            reverse=True,
        )

        self._vods_by_topic = sorted_by_topic
        self._topic_redirects = {}
        self._all_vods = all_vods
        self._vods_by_id = {(int(v["topic_id"]), int(v["message_id"])): v for v in all_vods}
        self._platforms = sorted(platforms_set)
        self._archive_summary = self._compute_archive_summary(all_vods, self._topics)
        self._job_vods = []
        self._fts_available = False
        self._total_indexed_vods = total

    @staticmethod
    def _compute_archive_summary(
        all_vods: list[dict[str, Any]],
        topics: dict[int, dict[str, Any]],
    ) -> dict[str, Any]:
        total_mb = 0.0
        total_sec = 0.0
        dur_cnt = 0
        size_cnt = 0
        multi_cnt = 0
        unmapped_cnt = 0
        dates: list[str] = []
        for v in all_vods:
            sz = float(v.get("size_mb_num") or 0.0)
            if sz > 0:
                total_mb += sz
                size_cnt += 1
            sec = float(v.get("duration_sec") or 0.0)
            if sec > 0:
                total_sec += sec
                dur_cnt += 1
            if int(v.get("parts") or 1) > 1:
                multi_cnt += 1
            if int(v.get("topic_id") or 0) <= 0:
                unmapped_cnt += 1
            d = v.get("date_ymd") or ""
            if d:
                dates.append(d)
        return {
            "total_vods": len(all_vods),
            "total_topics": len(topics),
            "total_size_gb": round(total_mb / 1024.0, 1),
            "avg_size_mb": round(total_mb / size_cnt, 1) if size_cnt else 0.0,
            "avg_duration_sec": round(total_sec / dur_cnt, 0) if dur_cnt else 0.0,
            "multi_count": multi_cnt,
            "unmapped_count": unmapped_cnt,
            "date_min": min(dates) if dates else "",
            "date_max": max(dates) if dates else "",
        }

    def _directory(self, date_mode: str) -> dict[str, dict[str, Any]]:
        """Aggregate the archive once per index snapshot and date mode."""
        if date_mode in self._directories:
            return self._directories[date_mode]

        def empty_stats() -> dict[str, Any]:
            return {"count": 0, "multi_count": 0, "duration_sec": 0, "size_mb": 0,
                    "last_date": "", "platforms": set()}

        buckets = {}
        for tid, topic in self._topics.items():
            sid = f"topic:{tid}"
            buckets[sid] = {
                **empty_stats(),
                "id": sid, "key": normalize_key(topic["display_name"]) or f"topic{tid}",
                "name": topic["display_name"], "aliases": topic["aliases"],
                "topic_id": tid, "topic_url": topic["topic_url"],
            }
        for v in self._all_vods:
            sid = v["streamer_id"]
            if not sid:
                continue
            if sid not in buckets:
                buckets[sid] = {
                    **empty_stats(),
                    "id": sid, "key": v["streamer_key"] or f'topic{v["topic_id"]}',
                    "name": v["topic_name"] or v["streamer"] or sid, "aliases": v["aliases"],
                    "topic_id": v["topic_id"], "topic_url": v["topic_url"],
                }
            row = buckets[sid]
            row["count"] += 1
            row["multi_count"] += int(v["parts"] > 1)
            row["duration_sec"] += v["duration_sec"]
            row["size_mb"] += v["size_mb_num"]
            row["last_date"] = max(row["last_date"], _effective_date(v, date_mode))
            if v["platform"]:
                row["platforms"].add(v["platform"])
        for row in buckets.values():
            row["duration_sec"] = round(row["duration_sec"])
            row["size_mb"] = round(row["size_mb"], 1)
            row["platforms"] = sorted(row["platforms"])
        ordered = sorted(buckets.values(), key=lambda row: (-row["count"], row["name"].lower()))
        self._directories[date_mode] = {row["id"]: row for row in ordered}
        return self._directories[date_mode]

    def get_profile(self, identity: str) -> dict[str, Any] | None:
        row = self._directory("recorded").get(identity)
        if not row:
            return None
        vods = (self._vods_by_topic.get(row["topic_id"], []) if row["topic_id"]
                else [v for v in self._all_vods if v["streamer_id"] == identity])
        days = Counter(v["date_rec"] for v in vods if v["date_rec"])
        return {
            **row, "first_recording": min(days, default=""), "last_recording": max(days, default=""),
            "activity": dict(sorted(days.items())),
            "platform_counts": dict(Counter(v["platform"] or "Unbekannt" for v in vods).most_common()),
        }

    def _filter_vods(
        self, pool: list[dict[str, Any]], *, parsed: dict[str, Any], profile: str,
        platforms: set[str], excluded_platforms: set[str], source: str, streamers: set[str], topic: str, date_mode: str,
        month: str, date_from: str, date_to: str, today: str, dur: str, size: str,
        parts: str, mapping: str, min_minutes: int, max_minutes: int,
    ) -> tuple[list[dict[str, Any]], dict[str, Any], list[dict[str, Any]]]:
        # A VOD failing only one selection contributes to alternatives in that group.
        # Keep the query and profile fixed, even when suggesting ways to widen a filter.
        directory = self._directory(date_mode)
        legacy_names = [s for s in streamers if not s.startswith(("topic:", "user:"))]
        counts = {key: Counter() for key in (
            "platform", "streamer", "source", "month", "dur", "size", "parts", "mapping", "range"
        )}
        totals = Counter()
        near_misses = Counter()
        matched = []
        try:
            end = date.fromisoformat(today)
        except ValueError:
            end = date.today()
        ranges = {f"{n}d": date.fromordinal(max(1, end.toordinal() - n + 1)).isoformat()
                  for n in (1, 7, 30, 90)}
        end_iso = end.isoformat()

        for v in pool:
            sid = v["streamer_id"]
            if profile and sid != profile:
                continue
            if parsed["platforms"] and v["platform"] not in parsed["platforms"]:
                continue
            if parsed["excluded_platforms"] and v["platform"] in parsed["excluded_platforms"]:
                continue
            if parsed["source"] not in ("", "all", v["source"]):
                continue
            if parsed["streamer"] and not _matches_streamer(v, parsed["streamer"]):
                continue
            n = v["parts"]
            if n < parsed["min_parts"] or (parsed["max_parts"] is not None and n > parsed["max_parts"]):
                continue

            day = _effective_date(v, date_mode)
            sec, mb = v["duration_sec"], v["size_mb_num"]
            length = ("short" if sec < 1800 else "med" if sec <= 7200 else "long") if sec > 0 else ""
            volume = ("sm" if mb < 500 else "md" if mb <= 2048 else "lg") if mb > 0 else ""
            values = {
                "platform": v["platform"], "streamer": sid, "source": v["source"], "month": day[:7],
                "dur": length, "size": volume, "parts": "multi" if n > 1 else "single",
                "mapping": "mapped" if v["topic_id"] > 0 else "unmapped",
            }
            failed = []
            if platforms and v["platform"] not in platforms:
                failed.append("platform")
            if excluded_platforms and v["platform"] in excluded_platforms:
                failed.append("exclude_platform")
            if streamers and sid not in streamers:
                if not legacy_names or not any(_matches_streamer(v, s) for s in legacy_names):
                    failed.append("streamer")
            if topic and str(v["topic_id"]) != topic:
                failed.append("topic_id")
            if source and source != v["source"]:
                failed.append("source")
            if month and month != day[:7]:
                failed.append("month")
            if (date_from or date_to) and (not day or day < date_from or (date_to and day > date_to)):
                failed.append("range")
            if ((dur and dur != length) or (min_minutes and sec < min_minutes * 60)
                    or (max_minutes and not 0 < sec <= max_minutes * 60)):
                failed.append("dur")
            if size and size != volume:
                failed.append("size")
            if parts and parts != values["parts"]:
                failed.append("parts")
            if mapping and mapping != values["mapping"]:
                failed.append("mapping")

            if not failed:
                matched.append(v)
            elif not matched:
                near_misses[tuple(failed)] += 1
            if len(failed) <= 1:
                for key, value in values.items():
                    if not failed or failed[0] == key:
                        totals[key] += 1
                        if value:
                            counts[key][value] += 1
            # Platform facets also ignore exclude_platform so excluded platforms still show their count.
            if failed and all(key in ("platform", "exclude_platform") for key in failed) and failed != ["platform"]:
                totals["platform"] += 1
                if values["platform"]:
                    counts["platform"][values["platform"]] += 1
            # Quick ranges replace both date inputs and the selected month.
            if not failed or all(key in ("range", "month") for key in failed):
                totals["range"] += 1
                for key, start in ranges.items():
                    if start <= day <= end_iso:
                        counts["range"][key] += 1

        alternatives = []
        if not matched and near_misses:
            fewest = min(map(len, near_misses))
            alternatives = [{"remove": keys, "count": n} for keys, n in near_misses.most_common()
                            if len(keys) == fewest][:3]
        streamer_rows = [
            {"id": sid, "key": row["key"], "name": row["name"], "topic_id": row["topic_id"],
             "aliases": row["aliases"], "count": counts["streamer"][sid]}
            for sid, row in directory.items() if row["count"] and (not profile or profile == sid)
        ]
        facets = {
            "platforms": [{"id": p, "count": counts["platform"][p]} for p in self._platforms],
            "streamers": streamer_rows,
            "sources": {s: counts["source"][s] for s in ("streamrecorder", "rss", "legacy", "manual")},
            "months": [{"key": m, "label": _MONTH_LABELS.get(m[5:7], m[5:7]), "count": n}
                       for m, n in sorted(counts["month"].items())[-12:]],
            "totals": totals,
            **{k: counts[k] for k in ("dur", "size", "parts", "mapping", "range")},
        }
        return matched, facets, alternatives

    def _query_vods_fts_keys(self, query: str) -> list[dict[str, Any]] | None:
        fts_query = _build_fts_query(query)
        if not fts_query or not self._fts_available or not os.path.exists(STATE_DB_FILE):
            return None
        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(f"file:{STATE_DB_FILE}?mode=ro", uri=True, timeout=5.0)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                """
                SELECT v.topic_id, v.message_id, bm25(vod_index_fts) AS rank
                FROM vod_index_fts f
                JOIN vod_index v ON v.id = f.rowid
                WHERE vod_index_fts MATCH ?
                ORDER BY rank ASC, v.finished_at DESC, v.id DESC
                """,
                (fts_query,),
            ).fetchall()
            matched: list[dict[str, Any]] = []
            for row in rows:
                entry = self._vods_by_id.get((int(row["topic_id"]), int(row["message_id"])))
                if entry is not None:
                    matched.append(entry)
            return matched
        except sqlite3.OperationalError as exc:
            logger.warning("FTS5-Suche fehlgeschlagen (Fallback aktiv): %s", exc)
            return None
        finally:
            if conn is not None:
                conn.close()

    def _find_spotlight(
        self,
        query: str,
        streamer: str,
        streamers_facet: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        target_norm = normalize_key(streamer) if streamer else normalize_key(query)
        if not target_norm:
            return None
        if streamer and streamer.isdecimal():
            tid = streamer.lstrip("0") or "0"
            for s in streamers_facet:
                if str(s["topic_id"]) == tid:
                    return s
        for s in streamers_facet:
            if s["key"] == target_norm:
                return s
            if any(normalize_key(a) == target_norm for a in (s.get("aliases") or [])):
                return s
        if len(target_norm) >= 3:
            for s in streamers_facet:
                if target_norm in s["key"] or s["key"].startswith(target_norm):
                    return s
        return None

    def search_vods(
        self,
        query: str = "",
        *,
        mode: str = "all",
        platform: str = "",
        exclude_platform: str = "",
        source: str = "",
        streamer: str = "",
        topic_id: str = "",
        profile: str = "",
        today: str = "",
        date_mode: str = "recorded",
        month: str = "",
        date_from: str = "",
        date_to: str = "",
        dur: str = "",
        size: str = "",
        multi_only: bool = False,
        parts_filter: str = "",
        mapping: str = "",
        min_minutes: int = 0,
        max_minutes: int = 0,
        sort: str = "newest",
        offset: int = 0,
        limit: int = 30,
        auto_refresh: bool = False,
    ) -> dict[str, Any]:
        if auto_refresh:
            self.refresh_if_needed()
        q = (query or "").strip()
        parsed_q = _parse_search_query(q)
        mode_clean = (mode or "all").strip().lower()
        plat_set = {p.strip().lower() for p in (platform or "").split(",") if p.strip()}
        excl_plat_set = {p.strip().lower() for p in (exclude_platform or "").split(",") if p.strip()}
        # Values in one platform list are alternatives. The sidebar and query
        # are independent constraints, including an empty intersection.
        query_platforms = parsed_q["platforms"]
        platforms = plat_set or query_platforms or None
        if plat_set and query_platforms:
            platforms = plat_set & query_platforms
        all_excluded_platforms = excl_plat_set | parsed_q["excluded_platforms"]
        if platforms is not None and all_excluded_platforms:
            platforms = platforms - all_excluded_platforms
        src_clean = (source or "").strip().lower()
        streamers = {name.strip() for name in streamer.split(",") if name.strip()}
        dm_clean = "uploaded" if str(date_mode or "").strip().lower() == "uploaded" else "recorded"
        month_clean = (month or "").strip()[:7]
        d_from = _iso_to_date_str(date_from)
        d_to = _iso_to_date_str(date_to)
        effective_today = _iso_to_date_str(today) or date.today().isoformat()
        dur_clean = (dur or "").strip().lower()
        size_clean = (size or "").strip().lower()
        sort_clean = (sort or ("relevance" if parsed_q["fts_terms"] else "newest")).strip().lower()
        off = max(0, int(offset))
        lim = max(1, min(50000, int(limit)))
        topic_filter = str(topic_id or "").strip()
        profile_clean = str(profile or "").strip()
        redirect_info: dict[str, Any] | None = None
        if profile_clean:
            profile_clean, redirect_info = self.resolve_identity(profile_clean)
        if topic_filter.isdigit():
            old_tid = int(topic_filter)
            new_tid = self.resolve_topic_id(old_tid)
            if new_tid != old_tid:
                topic_filter = str(new_tid)
                if redirect_info is None:
                    target_topic = self._topics.get(new_tid)
                    redirect_info = {
                        "from": f"topic:{old_tid}",
                        "to": f"topic:{new_tid}",
                        "from_topic_id": old_tid,
                        "to_topic_id": new_tid,
                        "target_name": target_topic["display_name"] if target_topic else f"Topic #{new_tid}",
                    }
        if streamers:
            resolved_streamers: set[str] = set()
            for s in streamers:
                resolved_s, _ = self.resolve_identity(s)
                if s.isdigit():
                    r_tid = self.resolve_topic_id(int(s))
                    resolved_s = str(r_tid)
                resolved_streamers.add(resolved_s)
            streamers = resolved_streamers
        parts_clean = parts_filter if parts_filter in ("multi", "single") else ""
        mapping_clean = mapping if mapping in ("mapped", "unmapped") else ""

        cache_key = (
            self._fts_available, q, mode_clean, tuple(sorted(plat_set)), tuple(sorted(excl_plat_set)),
            src_clean, tuple(sorted(streamers)), topic_filter, profile_clean, effective_today,
            dm_clean, month_clean, d_from, d_to, dur_clean, size_clean, bool(multi_only),
            parts_clean, mapping_clean, int(min_minutes), int(max_minutes), sort_clean, off, lim,
        )
        cached = self._vod_query_cache.get(cache_key)
        if cached is not None:
            self._vod_query_cache.move_to_end(cache_key)
            return cached

        engine = "memory"
        pool: list[dict[str, Any]] | None = None
        has_text_terms = bool(parsed_q["fts_terms"] or parsed_q["phrases"])
        if has_text_terms and self._source == "sqlite" and self._fts_available:
            pool = self._query_vods_fts_keys(q)
            if pool is not None:
                engine = "fts5"

        if not has_text_terms:
            pool = list(self._all_vods)
        else:
            terms = [term.lower() for term in parsed_q["fts_terms"]]
            memory_items = self._all_vods if pool is None else self._job_vods
            if pool is None:
                pool = []
            for item in memory_items:
                blob = _item_search_blob(item)
                if all(term in blob for term in terms):
                    pool.append(item)

            # Topic titles and aliases can change independently of the FTS index.
            keys = [normalize_key(term) for term in terms]
            seen = {(v["topic_id"], v["message_id"]) for v in pool}
            for tid, topic in self._topics.items():
                aliases = topic["norm_aliases"]
                remaining = [
                    term for term, key in zip(terms, keys)
                    if not any(term in raw or (key and key in norm) for raw, norm in aliases)
                ]
                if len(remaining) == len(terms):
                    continue
                for vod in self._vods_by_topic.get(tid, []):
                    if (tid, vod["message_id"]) in seen:
                        continue
                    if remaining:
                        blob = _item_search_blob(vod)
                        if not all(term in blob for term in remaining):
                            continue
                    pool.append(vod)

        directory = self._directory(dm_clean)
        similar = []
        if not pool and has_text_terms and not profile_clean:
            similar = _similar_streamers(q, (s for s in directory.values() if s["count"]))
            if similar:
                ids = {s["id"] for s in similar}
                pool = [v for v in self._all_vods if v["streamer_id"] in ids]

        # Exakte Phrasen & Ausschluesse (-term) nachpruefen
        if parsed_q["phrases"] or parsed_q["excludes"]:
            phrases_low = parsed_q["phrases"]
            excl_low = parsed_q["excludes"]
            pool = [
                item
                for item in pool
                if (
                    (blob := _item_search_blob(item))
                    and all(ph in blob for ph in phrases_low)
                    and not any(ex in blob for ex in excl_low)
                )
            ]

        eff_parts = parts_clean
        eff_mapping = mapping_clean
        if mode_clean == "multi" or multi_only:
            if eff_parts == "single":
                pool = []
            eff_parts = "multi"
        if mode_clean == "unmapped":
            if eff_mapping == "mapped":
                pool = []
            eff_mapping = "unmapped"
        matched, facets, alternatives = self._filter_vods(
            pool, parsed=parsed_q, profile=profile_clean, platforms=plat_set,
            excluded_platforms=excl_plat_set, streamers=streamers,
            topic=topic_filter, source="" if src_clean == "all" else src_clean,
            date_mode=dm_clean, month=month_clean, date_from=d_from, date_to=d_to, today=effective_today,
            dur=dur_clean if dur_clean in ("short", "med", "long") else "",
            size=size_clean if size_clean in ("sm", "md", "lg") else "",
            parts=eff_parts,
            mapping=eff_mapping,
            min_minutes=min_minutes, max_minutes=max_minutes,
        )

        if sort_clean == "upload_newest":
            matched = sorted(matched, key=lambda x: (_iso_to_epoch(x.get("finished_at") or ""), x.get("message_id") or 0), reverse=True)
        elif sort_clean == "oldest":
            matched = sorted(
                matched,
                key=lambda x: (_effective_date(x, dm_clean) or "9999-99-99", x.get("message_id") or 0),
            )
        elif sort_clean == "longest":
            matched = sorted(matched, key=lambda x: (float(x.get("duration_sec") or 0.0), _effective_date(x, dm_clean)), reverse=True)
        elif sort_clean == "largest":
            matched = sorted(matched, key=lambda x: (float(x.get("size_mb_num") or 0.0), _effective_date(x, dm_clean)), reverse=True)
        elif sort_clean == "parts":
            matched = sorted(matched, key=lambda x: (int(x.get("parts") or 1), _effective_date(x, dm_clean)), reverse=True)
        elif sort_clean == "newest" or (sort_clean == "relevance" and not has_text_terms):
            if dm_clean == "uploaded":
                matched = sorted(
                    matched,
                    key=lambda x: (x.get("finished_at") or "", x.get("recorded_at") or "", x.get("message_id") or 0),
                    reverse=True,
                )
            else:
                matched = sorted(
                    matched,
                    key=lambda x: (x.get("recorded_at") or x.get("finished_at") or "", x.get("finished_at") or "", x.get("message_id") or 0),
                    reverse=True,
                )

        total = len(matched)
        page = matched[off: off + lim]
        spotlight = None
        if not profile_clean and len(streamers) <= 1:
            selected = next(iter(streamers), parsed_q["streamer"])
            spotlight = directory.get(selected) or self._find_spotlight(
                " ".join(parsed_q["fts_terms"]), selected, list(directory.values()),
            )

        result = {
            "rev": self.revision_token(),
            "profile": self.get_profile(profile_clean) if profile_clean else None,
            "redirect": redirect_info,
            "redirects": self.redirects_payload(),
            "similar": [s["name"] for s in similar],
            "alternatives": alternatives,
            "schema_version": SCHEMA_VERSION,
            "source": self._source,
            "engine": engine,
            "fts_available": self._fts_available,
            "query": q,
            "topic_name": next((topic["display_name"] for tid, topic in self._topics.items() if str(tid) == topic_filter), ""),
            "mode": mode_clean,
            "date_mode": dm_clean,
            "platform": ",".join(sorted(platforms or ())),
            "exclude_platform": ",".join(sorted(all_excluded_platforms)),
            "date_from": d_from,
            "date_to": d_to,
            "month": month_clean,
            "sort": sort_clean,
            "offset": off,
            "limit": lim,
            "total": total,
            "has_more": (off + len(page)) < total,
            "channel": f"@{CHANNEL_USERNAME}" if CHANNEL_USERNAME else FORUM_CHAT_ID,
            "platforms": self._platforms,
            "archive": self._archive_summary,
            "facets": facets,
            "spotlight": spotlight,
            "total_topics": len(self._topics),
            "indexed_vods": self._total_indexed_vods,
            "count": len(page),
            "results": page,
        }
        self._vod_query_cache[cache_key] = result
        if len(self._vod_query_cache) > self._VOD_CACHE_MAX:
            self._vod_query_cache.popitem(last=False)
        return result

    def _suggest_topic_for_name(self, name: str) -> dict[str, Any] | None:
        norm = normalize_key(name)
        if not norm:
            return None
        best: tuple[tuple[int, int], dict[str, Any]] | None = None
        for topic in self._topics.values():
            for _, alias_norm in topic["norm_aliases"]:
                if not alias_norm:
                    continue
                if alias_norm == norm:
                    rank = (0, len(alias_norm))
                elif len(norm) >= 4 and len(alias_norm) >= 4 and (alias_norm.startswith(norm) or norm.startswith(alias_norm)):
                    rank = (1, abs(len(alias_norm) - len(norm)))
                elif len(norm) >= 4 and len(alias_norm) >= 4 and (alias_norm in norm or norm in alias_norm):
                    rank = (2, abs(len(alias_norm) - len(norm)))
                else:
                    continue
                if best is None or rank < best[0]:
                    best = (
                        rank,
                        {
                            "topic_id": topic["topic_id"],
                            "display_name": topic["display_name"],
                            "topic_url": topic["topic_url"],
                        },
                    )
        return best[1] if best else None

    def get_unmapped_report(self, limit: int = 100) -> dict[str, Any]:
        lim = max(1, min(500, int(limit)))
        if lim in self._unmapped_cache:
            return self._unmapped_cache[lim]
        buckets: dict[str, dict[str, Any]] = {}
        total_unmapped = 0
        for v in self._all_vods:
            if int(v.get("topic_id") or 0) > 0:
                continue
            total_unmapped += 1
            raw_name = str(v.get("streamer") or v.get("topic_name") or "").strip()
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
                    "sample_url": v.get("url") or "",
                }
                buckets[norm] = b
            b["count"] += 1
            b["size_mb"] += float(v.get("size_mb_num") or 0.0)
            d = v.get("date_ymd") or ""
            if d > b["last_date"]:
                b["last_date"] = d
                b["sample_url"] = v.get("url") or b["sample_url"]
            if v.get("platform"):
                b["platforms"].add(v["platform"])
            if v.get("source"):
                b["sources"].add(v["source"])

        items = sorted(buckets.values(), key=lambda x: (-x["count"], x["name"].lower()))[:lim]
        out = []
        for b in items:
            out.append({
                "key": b["key"],
                "name": b["name"],
                "count": b["count"],
                "size_mb": round(b["size_mb"], 1),
                "last_date": b["last_date"],
                "platforms": sorted(b["platforms"]),
                "sources": sorted(b["sources"]),
                "sample_url": b["sample_url"],
                "suggested_topic": self._suggest_topic_for_name(b["name"]) if b["key"] != "(unbekannt)" else None,
            })
        result = {
            "rev": self.revision_token(),
            "total_unmapped_vods": total_unmapped,
            "unique_streamers": len(buckets),
            "results": out,
        }
        self._unmapped_cache[lim] = result
        return result

    def get_streamers(
        self,
        query: str = "",
        *,
        sort: str = "count",
        date_mode: str = "recorded",
        auto_refresh: bool = False,
    ) -> dict[str, Any]:
        if auto_refresh:
            self.refresh_if_needed()
        dm_clean = "uploaded" if str(date_mode or "").strip().lower() == "uploaded" else "recorded"
        q_raw = (query or "").strip().lower()
        q_norm = normalize_key(q_raw)
        sort_clean = (sort or "count").strip().lower()

        directory = self._directory(dm_clean)
        items = []
        for row in directory.values():
            if q_raw:
                fields = [row["name"], row["key"], *row["aliases"], *row["platforms"]]
                if not (row["topic_id"] and q_raw == str(row["topic_id"])) and not any(
                    q_raw in field.lower() or (q_norm and q_norm in normalize_key(field))
                    for field in fields
                ):
                    continue
            items.append(row)

        similar = []
        if q_raw and not items:
            similar = _similar_streamers(query.strip(), directory.values())
            items = list(similar)
        if sort_clean == "name":
            items.sort(key=lambda x: x["name"].lower())
        elif sort_clean == "recent":
            items.sort(key=lambda x: (x["last_date"] or "", x["count"], x["name"].lower()), reverse=True)
        elif sort_clean == "size":
            items.sort(key=lambda x: (x["size_mb"], x["count"], x["name"].lower()), reverse=True)
        else:
            sort_clean = "count"
            items.sort(key=lambda x: (-x["count"], -(1 if x["topic_id"] > 0 else 0), x["name"].lower()))

        return {
            "rev": self.revision_token(),
            "redirects": self.redirects_payload(),
            "schema_version": SCHEMA_VERSION,
            "source": self._source,
            "query": (query or "").strip(),
            "sort": sort_clean,
            "date_mode": dm_clean,
            "channel": f"@{CHANNEL_USERNAME}" if CHANNEL_USERNAME else FORUM_CHAT_ID,
            "archive": self._archive_summary,
            "total": len(items),
            "similar": [s["name"] for s in similar],
            "count": len(items),
            "results": items,
        }

    def get_stats(self, date_mode: str = "recorded") -> dict[str, Any]:
        dm_clean = "uploaded" if str(date_mode or "").strip().lower() == "uploaded" else "recorded"
        if dm_clean in self._stats_cache:
            return self._stats_cache[dm_clean]
        plat_stats: dict[str, dict[str, Any]] = {}
        src_stats: dict[str, dict[str, Any]] = {
            "streamrecorder": {"id": "streamrecorder", "count": 0, "size_mb": 0.0},
            "rss": {"id": "rss", "count": 0, "size_mb": 0.0},
            "legacy": {"id": "legacy", "count": 0, "size_mb": 0.0},
            "manual": {"id": "manual", "count": 0, "size_mb": 0.0},
            "other": {"id": "other", "count": 0, "size_mb": 0.0},
        }
        month_stats: dict[str, dict[str, Any]] = {}

        for v in self._all_vods:
            sz = float(v.get("size_mb_num") or 0.0)
            plat = v.get("platform") or "unbekannt"
            pb = plat_stats.setdefault(plat, {"id": plat, "count": 0, "size_mb": 0.0})
            pb["count"] += 1
            pb["size_mb"] += sz

            src = v.get("source") or "other"
            if src not in src_stats:
                src = "other"
            src_stats[src]["count"] += 1
            src_stats[src]["size_mb"] += sz

            mo = _effective_month(v, dm_clean)
            if mo:
                mb = month_stats.setdefault(mo, {"key": mo, "label": f"{_MONTH_LABELS.get(mo[5:7], mo[5:7])} {mo[2:4]}", "count": 0, "size_mb": 0.0})
                mb["count"] += 1
                mb["size_mb"] += sz

        platforms_out = sorted(
            ({**p, "size_gb": round(p["size_mb"] / 1024.0, 1), "size_mb": round(p["size_mb"], 1)} for p in plat_stats.values()),
            key=lambda x: (-x["count"], x["id"]),
        )
        sources_out = [
            {**s, "size_gb": round(s["size_mb"] / 1024.0, 1), "size_mb": round(s["size_mb"], 1)}
            for s in src_stats.values()
            if s["count"] > 0 or s["id"] != "other"
        ]
        months_out = [
            {**m, "size_gb": round(m["size_mb"] / 1024.0, 1), "size_mb": round(m["size_mb"], 1)}
            for _, m in sorted(month_stats.items())
        ][-24:]
        top_streamers = sorted(
            (
                {**s, "size_gb": round(s["size_mb"] / 1024.0, 1)}
                for s in self._directory(dm_clean).values()
                if s["count"] > 0
            ),
            key=lambda x: (-x["count"], -x["size_mb"], x["name"].lower()),
        )[:30]
        result = {
            "rev": self.revision_token(),
            "schema_version": SCHEMA_VERSION,
            "date_mode": dm_clean,
            "archive": self._archive_summary,
            "platforms": platforms_out,
            "sources": sources_out,
            "months": months_out,
            "top_streamers": top_streamers,
        }
        self._stats_cache[dm_clean] = result
        return result

    def topic_feed(self, topic_id: int, limit: int = 30) -> str | None:
        topic = self._topics.get(int(topic_id))
        items = self._vods_by_topic.get(int(topic_id), [])[:max(1, min(100, int(limit)))]
        if topic is None and not items:
            return None
        name = topic["display_name"] if topic else f"Topic #{topic_id}"
        url = build_topic_url(int(topic_id))
        return build_rss_xml(
            title=f"RippersArchiv · {name}",
            link=url,
            description=f"Neueste archivierte VODs für {name}",
            items=items,
        )

    def recent_feed(self, limit: int = 50) -> str:
        items = self._all_vods[:max(1, min(100, int(limit)))]
        ch_url = f"https://t.me/{CHANNEL_USERNAME}" if CHANNEL_USERNAME else build_topic_url(1)
        return build_rss_xml(
            title="RippersArchiv · Neueste Uploads",
            link=ch_url,
            description="Die neuesten archivierten VODs über alle Topics",
            items=items,
        )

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
            "fts_available": self._fts_available,
            "platforms": self._platforms,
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


_REFRESH_TASK_KEY: Any = web.AppKey("refresh_task", asyncio.Task) if hasattr(web, "AppKey") else "refresh_task"


async def _on_startup(app: web.Application) -> None:
    await asyncio.to_thread(INDEX.refresh_if_needed)
    app[_REFRESH_TASK_KEY] = asyncio.create_task(_refresh_loop(app))


async def _on_cleanup(app: web.Application) -> None:
    task = app.get(_REFRESH_TASK_KEY)
    if task is not None and not task.done():
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


_INDEX_HTML_CACHE: dict[str, Any] = {"mtime": None, "public_url": None, "pages": {}}
_EXPORT_RATE_LIMIT: dict[str, list[float]] = {}
EXPORT_RATE_LIMIT_WINDOW_SECONDS = 60
EXPORT_RATE_LIMIT_MAX_REQUESTS = 20


def _client_ip(request: web.Request | None) -> str:
    if request is None:
        return "unknown"
    headers = getattr(request, "headers", None) or {}
    fwd = (headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    if fwd:
        return fwd
    return str(getattr(request, "remote", None) or "unknown")


def _build_dynamic_og_meta(request: web.Request | None) -> tuple[str, str, str] | None:
    """Erzeugt dynamische OpenGraph-Titel/Beschreibung fuer geteilte Filter-Links."""
    if request is None:
        return None
    query = getattr(request, "query", None)
    if not query:
        return None
    streamer = (query.get("streamer") or "").strip()
    topic_id_raw = (query.get("topic_id") or "").strip()
    q_text = (query.get("q") or "").strip()
    profile_id = (query.get("profile") or "").strip()
    if profile_id:
        profile_id, _ = INDEX.resolve_identity(profile_id)
        profile = INDEX._directory("recorded").get(profile_id)
        if profile:
            name = profile["name"]
            return (f"RippersArchiv · {name}", f'{profile["count"]} archivierte VODs von {name} im RippersArchiv.',
                    PUBLIC_SEARCH_URL + "?" + urlencode({"profile": profile_id}))
    if not streamer and not topic_id_raw and not q_text:
        return None

    title_parts: list[str] = ["RippersArchiv"]
    desc = "Durchsuche das RippersArchiv nach VODs, Streamern und Topics."
    url_params: dict[str, str] = {}

    if topic_id_raw.isdigit():
        tid = INDEX.resolve_topic_id(int(topic_id_raw))
        topic = INDEX._topics.get(tid)
        if topic:
            name = topic["display_name"]
            vod_cnt = len(INDEX._vods_by_topic.get(tid, []))
            title_parts.append(name)
            desc = f"{vod_cnt} archivierte VODs für {name} im RippersArchiv."
            url_params["topic_id"] = str(tid)
    if streamer:
        directory = INDEX._directory("recorded")
        resolved_keys = [INDEX.resolve_identity(key.strip())[0] for key in streamer.split(",") if key.strip()]
        names = [directory.get(key, {}).get("name", key) for key in resolved_keys]
        title_parts.append(", ".join(names[:3]) + (" …" if len(names) > 3 else ""))
        if len(names) == 1:
            rk = resolved_keys[0]
            cnt = (directory[rk]["count"] if rk in directory
                   else sum(1 for v in INDEX._all_vods if _matches_streamer(v, rk)))
            desc = f"{cnt} archivierte VODs von {names[0]} im RippersArchiv."
        url_params["streamer"] = ",".join(resolved_keys)
    if q_text:
        short_q = q_text[:48] + ("…" if len(q_text) > 48 else "")
        title_parts.append(f"Suche: {short_q}")
        if not streamer and not topic_id_raw:
            desc = f"Suchergebnisse für „{short_q}“ im RippersArchiv."
        url_params["q"] = q_text

    if len(title_parts) == 1:
        return None
    og_title = " · ".join(title_parts)
    og_url = PUBLIC_SEARCH_URL + (f"?{urlencode(url_params)}" if url_params else "")
    return og_title, desc, og_url


def _render_index_html(base_prefix: str = "", request: web.Request | None = None) -> str:
    index_path = STATIC_DIR / "index.html"
    try:
        mtime = index_path.stat().st_mtime
    except OSError:
        mtime = None
    if _INDEX_HTML_CACHE["mtime"] != mtime or _INDEX_HTML_CACHE["public_url"] != PUBLIC_SEARCH_URL:
        _INDEX_HTML_CACHE["mtime"] = mtime
        _INDEX_HTML_CACHE["public_url"] = PUBLIC_SEARCH_URL
        _INDEX_HTML_CACHE["pages"] = {}
    cached = _INDEX_HTML_CACHE["pages"].get(base_prefix)
    if cached is None:
        page = index_path.read_text(encoding="utf-8")
        page = page.replace("__PUBLIC_SEARCH_URL__", html.escape(PUBLIC_SEARCH_URL, quote=True))
        page = page.replace("__BASE_PREFIX__", base_prefix)
        _INDEX_HTML_CACHE["pages"][base_prefix] = page
        cached = page

    dyn = _build_dynamic_og_meta(request)
    if not dyn:
        return cached
    og_title, og_desc, og_url = dyn
    esc_title = html.escape(og_title, quote=True)
    esc_desc = html.escape(og_desc, quote=True)
    esc_url = html.escape(og_url, quote=True)
    out = cached
    out = out.replace("<title>RippersArchiv</title>", f"<title>{esc_title}</title>", 1)
    out = out.replace(
        '<meta property="og:title" content="RippersArchiv · VOD-Suche">',
        f'<meta property="og:title" content="{esc_title}">',
        1,
    )
    out = out.replace(
        '<meta name="twitter:title" content="RippersArchiv · VOD-Suche">',
        f'<meta name="twitter:title" content="{esc_title}">',
        1,
    )
    out = out.replace(
        '<meta property="og:description" content="Durchsuche das RippersArchiv nach VODs, Streamern und Topics.">',
        f'<meta property="og:description" content="{esc_desc}">',
        1,
    )
    out = out.replace(
        '<meta name="twitter:description" content="Durchsuche das RippersArchiv nach VODs, Streamern und Topics.">',
        f'<meta name="twitter:description" content="{esc_desc}">',
        1,
    )
    out = out.replace(
        f'<meta property="og:url" content="{html.escape(PUBLIC_SEARCH_URL, quote=True)}">',
        f'<meta property="og:url" content="{esc_url}">',
        1,
    )
    return out


def _compute_api_etag(request: web.Request) -> str:
    rev = INDEX.revision_token()
    path_qs = str(getattr(request, "path_qs", "") or getattr(request, "path", ""))
    digest = hashlib.sha1(f"{rev}:{path_qs}".encode("utf-8")).hexdigest()[:16]
    return f'W/"{digest}"'


@web.middleware
async def _security_headers_middleware(request: web.Request, handler):
    req_path = getattr(request, "path", "") or ""
    req_headers = getattr(request, "headers", None) or {}
    is_cacheable_api = (
        getattr(request, "method", "GET") == "GET"
        and (req_path.startswith("/api/") or req_path.startswith("/search/api/"))
        and not req_path.endswith("/export")
    )

    etag = ""
    if is_cacheable_api:
        etag = _compute_api_etag(request)
        if req_headers.get("If-None-Match") == etag:
            return web.Response(
                status=304,
                headers={
                    "ETag": etag,
                    "Cache-Control": "no-cache",
                    "X-Content-Type-Options": "nosniff",
                    "X-Frame-Options": "SAMEORIGIN",
                    "Referrer-Policy": "strict-origin-when-cross-origin",
                },
            )

    response = await handler(request)
    headers = getattr(response, "headers", None)
    if headers is not None:
        headers.setdefault("X-Content-Type-Options", "nosniff")
        headers.setdefault("X-Frame-Options", "SAMEORIGIN")
        headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        if req_path.startswith("/static/") or req_path.startswith("/search/static/"):
            headers["Cache-Control"] = "no-cache, must-revalidate"
        if is_cacheable_api and getattr(response, "status", 200) == 200:
            headers.setdefault("ETag", etag)
            headers.setdefault("Cache-Control", "no-cache")
            accept_enc = str(req_headers.get("Accept-Encoding") or "").lower()
            raw_body = getattr(response, "body", None)
            if (
                "gzip" in accept_enc
                and isinstance(raw_body, (bytes, bytearray))
                and len(raw_body) > 1024
                and "Content-Encoding" not in headers
            ):
                response.body = gzip.compress(bytes(raw_body), compresslevel=5)
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
    return response


async def handle_index(request: web.Request) -> web.Response:
    req_path = getattr(request, "path", "") or ""
    base_prefix = "/search" if req_path.startswith("/search") else ""
    return web.Response(
        text=_render_index_html(base_prefix, request=request),
        content_type="text/html",
        charset="utf-8",
    )


async def handle_styles_css(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "styles.css")


async def handle_app_js(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "app.js")


async def handle_share_image(request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "share.png")


async def handle_search(request: web.Request) -> web.Response:
    q = request.query.get("q", "")
    try:
        limit = max(1, min(100, int(request.query.get("limit", "30"))))
    except ValueError:
        limit = 30
    data = INDEX.search(q, limit=limit, auto_refresh=False)
    return web.json_response(data)


def _extract_vod_filter_kwargs(request: web.Request, *, default_limit: int = 30, max_limit: int = 200) -> dict[str, Any]:
    try:
        offset = max(0, int(request.query.get("offset", "0")))
    except ValueError:
        offset = 0
    try:
        limit = max(1, min(max_limit, int(request.query.get("limit", str(default_limit)))))
    except ValueError:
        limit = default_limit

    def minutes(key: str) -> int:
        try:
            return max(0, int(request.query.get(key, "0")))
        except ValueError:
            return 0

    return {
        "parts_filter": request.query.get("parts", ""),
        "mapping": request.query.get("mapping", ""),
        "min_minutes": minutes("min_minutes"),
        "max_minutes": minutes("max_minutes"),
        "query": request.query.get("q", ""),
        "mode": request.query.get("mode", "all"),
        "platform": request.query.get("platform", ""),
        "exclude_platform": request.query.get("exclude_platform", ""),
        "source": request.query.get("source", ""),
        "streamer": request.query.get("streamer", ""),
        "profile": request.query.get("profile", ""),
        "today": request.query.get("today", ""),
        "topic_id": request.query.get("topic_id", ""),
        "date_mode": request.query.get("date_mode", "recorded"),
        "month": request.query.get("month", ""),
        "date_from": request.query.get("from", ""),
        "date_to": request.query.get("to", ""),
        "dur": request.query.get("dur", ""),
        "size": request.query.get("size", ""),
        "multi_only": str(request.query.get("multi", "")).strip().lower() in ("1", "true", "yes"),
        "sort": request.query.get("sort", ""),
        "offset": offset,
        "limit": limit,
    }


async def handle_vod_search(request: web.Request) -> web.Response:
    kw = _extract_vod_filter_kwargs(request, default_limit=30, max_limit=200)
    data = INDEX.search_vods(**kw)
    return web.json_response(data)


async def handle_export(request: web.Request) -> web.Response:
    now = time.time()
    client_ip = _client_ip(request)
    if len(_EXPORT_RATE_LIMIT) > 256:
        stale_ips = [
            ip for ip, timestamps in _EXPORT_RATE_LIMIT.items()
            if not any(now - ts < EXPORT_RATE_LIMIT_WINDOW_SECONDS for ts in timestamps)
        ]
        for ip in stale_ips:
            _EXPORT_RATE_LIMIT.pop(ip, None)
    recent = [
        ts for ts in _EXPORT_RATE_LIMIT.get(client_ip, [])
        if now - ts < EXPORT_RATE_LIMIT_WINDOW_SECONDS
    ]
    if len(recent) >= EXPORT_RATE_LIMIT_MAX_REQUESTS:
        _EXPORT_RATE_LIMIT[client_ip] = recent
        return web.json_response({"error": "Too many export requests"}, status=429)
    recent.append(now)
    _EXPORT_RATE_LIMIT[client_ip] = recent

    fmt = (request.query.get("format", "csv") or "csv").strip().lower()
    kw = _extract_vod_filter_kwargs(request, default_limit=50000, max_limit=50000)
    kw["offset"] = 0
    data = INDEX.search_vods(**kw)
    rows = data["results"]

    if fmt == "json":
        payload = {
            "total": data["total"],
            "exported": len(rows),
            "query": data["query"],
            "results": rows,
        }
        return web.Response(
            text=json.dumps(payload, ensure_ascii=False, indent=2),
            content_type="application/json",
            headers={"Content-Disposition": 'attachment; filename="vod_export.json"'},
        )

    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "date_recorded", "date_uploaded", "streamer", "topic_name", "topic_id",
        "title", "platform", "source", "duration", "size_mb", "parts", "message_id", "url",
    ])
    for v in rows:
        writer.writerow([
            _csv_safe(v.get("date_rec") or ""),
            _csv_safe(v.get("date_up") or ""),
            _csv_safe(v.get("streamer") or ""),
            _csv_safe(v.get("topic_display_name") or ""),
            v.get("topic_id") or 0,
            _csv_safe(v.get("title") or ""),
            _csv_safe(v.get("platform") or ""),
            _csv_safe(v.get("source") or ""),
            _csv_safe(v.get("duration") or ""),
            v.get("size_mb") if v.get("size_mb") is not None else "",
            v.get("parts") or 1,
            v.get("message_id") or 0,
            _csv_safe(v.get("url") or ""),
        ])
    return web.Response(
        text="\ufeff" + buf.getvalue(),
        content_type="text/csv",
        headers={"Content-Disposition": 'attachment; filename="vod_export.csv"'},
    )


async def handle_filter_feed(request: web.Request) -> web.Response:
    kw = _extract_vod_filter_kwargs(request, default_limit=50, max_limit=100)
    kw["offset"] = 0
    data = INDEX.search_vods(**kw)
    directory = INDEX._directory("recorded")
    names = [directory.get(key, {}).get("name", key) for key in kw["streamer"].split(",")]
    excl_label = f"ohne {kw['exclude_platform']}" if kw.get("exclude_platform") else ""
    label_parts = [p for p in ((data["profile"] or {}).get("name"), data["query"], ", ".join(names), kw["platform"], excl_label, kw["source"]) if p and p != "all"]
    title = "RippersArchiv · " + (" / ".join(label_parts) if label_parts else "Filter")
    ch_url = f"https://t.me/{CHANNEL_USERNAME}" if CHANNEL_USERNAME else build_topic_url(1)
    xml_body = build_rss_xml(
        title=title,
        link=ch_url,
        description=f"{data['total']} Treffer",
        items=data["results"],
    )
    return web.Response(text=xml_body, content_type="application/rss+xml")


async def handle_stats(request: web.Request) -> web.Response:
    dm = request.query.get("date_mode", "recorded")
    return web.json_response(INDEX.get_stats(date_mode=dm))


async def handle_streamers(request: web.Request) -> web.Response:
    q = request.query.get("q", "")
    sort = request.query.get("sort", "count")
    dm = request.query.get("date_mode", "recorded")
    return web.json_response(INDEX.get_streamers(q, sort=sort, date_mode=dm))


async def handle_unmapped(request: web.Request) -> web.Response:
    try:
        limit = max(1, min(500, int(request.query.get("limit", "100"))))
    except ValueError:
        limit = 100
    return web.json_response(INDEX.get_unmapped_report(limit=limit))


async def handle_recent_vods(request: web.Request) -> web.Response:
    platform = request.query.get("platform", "")
    date_from = request.query.get("from", "")
    date_to = request.query.get("to", "")
    try:
        limit = max(1, min(200, int(request.query.get("limit", "50"))))
    except ValueError:
        limit = 50
    data = INDEX.search_vods("", platform=platform, date_from=date_from, date_to=date_to, limit=limit)
    return web.json_response(data)


async def handle_recent_feed(request: web.Request) -> web.Response:
    xml_body = INDEX.recent_feed(limit=50)
    return web.Response(text=xml_body, content_type="application/rss+xml")


async def handle_topic_feed(request: web.Request) -> web.Response:
    raw = request.match_info.get("topic_id", "")
    try:
        topic_id = int(raw)
    except ValueError:
        return web.Response(status=400, text="Invalid topic_id")
    resolved = INDEX.resolve_topic_id(topic_id)
    if resolved != topic_id:
        req_path = getattr(request, "path", "") or ""
        base_prefix = "/search" if req_path.startswith("/search") else ""
        return web.Response(status=301, headers={"Location": f"{base_prefix}/feed/{resolved}.xml"})
    xml_body = INDEX.topic_feed(topic_id, limit=30)
    if xml_body is None:
        return web.Response(status=404, text="Topic not found")
    return web.Response(text=xml_body, content_type="application/rss+xml")


async def handle_health(request: web.Request) -> web.Response:
    return web.json_response(
        {
            "status": "ok",
            "rev": INDEX.revision_token(),
            "schema_version": SCHEMA_VERSION,
            "source": INDEX._source,
            "fts_available": INDEX._fts_available,
            "topics": len(INDEX._topics),
            "indexed_vods": INDEX._total_indexed_vods,
        }
    )


def create_app() -> web.Application:
    app = web.Application(middlewares=[_security_headers_middleware])
    app.router.add_get("/", handle_index)
    app.router.add_get("/search", handle_index)
    app.router.add_get("/search/", handle_index)
    app.router.add_get("/share.png", handle_share_image)
    app.router.add_get("/search/share.png", handle_share_image)
    app.router.add_get("/static/styles.css", handle_styles_css)
    app.router.add_get("/search/static/styles.css", handle_styles_css)
    app.router.add_get("/static/app.js", handle_app_js)
    app.router.add_get("/search/static/app.js", handle_app_js)
    app.router.add_get("/api/search", handle_search)
    app.router.add_get("/search/api/search", handle_search)
    app.router.add_get("/api/vods", handle_vod_search)
    app.router.add_get("/search/api/vods", handle_vod_search)
    app.router.add_get("/api/recent", handle_recent_vods)
    app.router.add_get("/search/api/recent", handle_recent_vods)
    app.router.add_get("/api/export", handle_export)
    app.router.add_get("/search/api/export", handle_export)
    app.router.add_get("/api/stats", handle_stats)
    app.router.add_get("/search/api/stats", handle_stats)
    app.router.add_get("/api/streamers", handle_streamers)
    app.router.add_get("/search/api/streamers", handle_streamers)
    app.router.add_get("/api/unmapped", handle_unmapped)
    app.router.add_get("/search/api/unmapped", handle_unmapped)
    app.router.add_get("/feed/filter.xml", handle_filter_feed)
    app.router.add_get("/search/feed/filter.xml", handle_filter_feed)
    app.router.add_get("/feed/recent.xml", handle_recent_feed)
    app.router.add_get("/search/feed/recent.xml", handle_recent_feed)
    app.router.add_get("/feed/{topic_id}.xml", handle_topic_feed)
    app.router.add_get("/search/feed/{topic_id}.xml", handle_topic_feed)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/search/health", handle_health)
    app.on_startup.append(_on_startup)
    app.on_cleanup.append(_on_cleanup)
    return app


if __name__ == "__main__":
    web.run_app(create_app(), host="0.0.0.0", port=PORT)
