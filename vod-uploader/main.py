import os
import re
import glob
import math
import shutil
import asyncio
import logging
import uuid
import time
import secrets
import json
import html
import hmac
import threading
import collections
from datetime import datetime
import aiohttp
from aiohttp import web, ClientSession, ClientTimeout, ClientError, ClientPayloadError
from telethon import TelegramClient, events, Button
from telethon.sessions import StringSession
from telethon.tl.types import DocumentAttributeVideo, DocumentAttributeFilename
from dotenv import load_dotenv, find_dotenv
from fast_uploader import fast_upload_file, get_video_metadata, parse_duration_to_seconds
from topic_manager import topic_manager
from rss_archiver import (
    RssArchiver,
    RssItem,
    LiveStream,
    NotubeChallengeError,
    NotubePermanentError,
    is_live_error,
    is_members_only_error,
    is_permanent_error,
)
from template_loader import LOGIN_HTML, DASHBOARD_HTML, TOPICS_HTML, STATIC_DIR
from job_store import JobStore

# 1. Lade .env Datei falls vorhanden
dotenv_file = find_dotenv(usecwd=True)
if dotenv_file:
    load_dotenv(dotenv_file)
else:
    load_dotenv()

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger('vod_uploader')

API_ID_RAW = os.getenv('TELEGRAM_API_ID')
if not API_ID_RAW:
    raise ValueError("TELEGRAM_API_ID Umgebungsvariable oder in .env fehlt!")
API_ID = int(API_ID_RAW)

API_HASH = os.getenv('TELEGRAM_API_HASH')
if not API_HASH:
    raise ValueError("TELEGRAM_API_HASH Umgebungsvariable oder in .env fehlt!")

BOT_TOKEN = os.getenv('TELEGRAM_BOT_TOKEN')
if not BOT_TOKEN:
    raise ValueError("TELEGRAM_BOT_TOKEN Umgebungsvariable oder in .env fehlt!")

USER_SESSION_STRING = os.getenv('TELEGRAM_USER_SESSION_STRING', '').strip() or None
USER_SESSION_FILE = os.getenv('TELEGRAM_USER_SESSION_FILE', '').strip() or None
BOT_SESSION_FILE = os.getenv('BOT_SESSION_FILE', 'vod_bot_session').strip() or 'vod_bot_session'

DEFAULT_CHAT_ID = os.getenv('TELEGRAM_CHAT_ID')
if not DEFAULT_CHAT_ID:
    raise ValueError("TELEGRAM_CHAT_ID Umgebungsvariable oder in .env fehlt!")

DEFAULT_FORUM_CHAT_ID = os.getenv('TELEGRAM_FORUM_CHAT_ID')
FORWARD_DROP_AUTHOR = os.getenv('FORWARD_DROP_AUTHOR', 'true').lower() in ('true', '1', 'yes')

# Maximale Dateigröße vor dem Aufteilen und Zielgröße pro Segment
# Bot-Limit: 2000 MiB -> 1.8 GiB / 1.4 GiB; Premium-User-Limit: 4000 MiB -> 3.7 GiB / 3.2 GiB
BOT_SPLIT_THRESHOLD_BYTES = int(1.8 * 1024 * 1024 * 1024)
BOT_TARGET_PART_SIZE_BYTES = int(1.4 * 1024 * 1024 * 1024)
PREMIUM_SPLIT_THRESHOLD_BYTES = int(3.7 * 1024 * 1024 * 1024)
PREMIUM_TARGET_PART_SIZE_BYTES = int(3.2 * 1024 * 1024 * 1024)
SPLIT_THRESHOLD_BYTES = BOT_SPLIT_THRESHOLD_BYTES
TARGET_PART_SIZE_BYTES = BOT_TARGET_PART_SIZE_BYTES
UPLOAD_SPLIT_THRESHOLD_GB_RAW = os.getenv('UPLOAD_SPLIT_THRESHOLD_GB', '').strip()
UPLOAD_TARGET_PART_GB_RAW = os.getenv('UPLOAD_TARGET_PART_GB', '').strip()
PARALLEL_WORKERS = int(os.getenv('PARALLEL_UPLOAD_WORKERS', '3'))
FFMPEG_THREADS = int(os.getenv('FFMPEG_THREADS', '2'))
ALLOWED_DASHBOARD_USERS = os.getenv('ALLOWED_DASHBOARD_USERS', '@Ripperchieff,@x42067')
DASHBOARD_PUBLIC_URL = os.getenv('DASHBOARD_PUBLIC_URL', 'https://02njtne.cserverhost.cloud/voduploader').strip().rstrip('/')
TELEGRAM_CHANNEL_USERNAME = os.getenv('TELEGRAM_CHANNEL_USERNAME', 'RippersArchiv').strip().lstrip('@')
MAX_DASHBOARD_SESSION_TTL_SECONDS = 86400  # Harte Obergrenze: 24 Stunden
DASHBOARD_SESSION_TTL_SECONDS = min(
    MAX_DASHBOARD_SESSION_TTL_SECONDS,
    max(60, int(os.getenv('DASHBOARD_SESSION_TTL_SECONDS', str(MAX_DASHBOARD_SESSION_TTL_SECONDS)))),
)
INTERNAL_API_TOKEN = os.getenv('INTERNAL_API_TOKEN', '').strip() or None
ALERT_CHAT_ID = os.getenv('ALERT_CHAT_ID', '').strip() or None
ALERT_COOLDOWN_SECONDS = max(60, int(os.getenv('ALERT_COOLDOWN_SECONDS', '21600')))
DOWNLOAD_INACTIVITY_TIMEOUT = int(os.getenv('DOWNLOAD_INACTIVITY_TIMEOUT', '120'))
DOWNLOAD_CHUNK_SIZE = max(64 * 1024, int(os.getenv('DOWNLOAD_CHUNK_SIZE', str(1024 * 1024))))

# --- rss.app Archiv ---
RSS_ENABLED = os.getenv('RSS_ENABLED', 'true').lower() in ('true', '1', 'yes')
RSS_OPML_FILE = os.getenv('RSS_OPML_FILE', 'rss-app-opml.xml')
RSS_FEED_URLS = [u.strip() for u in os.getenv('RSS_FEED_URLS', '').replace('\n', ',').split(',') if u.strip()]
RSS_FEED_TITLES = [t.strip() for t in os.getenv('RSS_FEED_TITLES', '').split(',') if t.strip()]
RSS_STATE_FILE = os.getenv('RSS_STATE_FILE', 'rss_data/rss_state.json')
RSS_POLL_INTERVAL = int(os.getenv('RSS_POLL_INTERVAL_SECONDS', '900'))
RSS_INITIAL_BACKFILL = os.getenv('RSS_INITIAL_BACKFILL', 'false').lower() in ('true', '1', 'yes')
RSS_MAX_ITEM_AGE_HOURS = int(os.getenv('RSS_MAX_ITEM_AGE_HOURS', '48'))
RSS_MAX_ITEMS_PER_POLL = int(os.getenv('RSS_MAX_ITEMS_PER_POLL', '10'))
RSS_RETENTION_DAYS = int(os.getenv('RSS_STATE_RETENTION_DAYS', '90'))
RSS_ALLOW_LIVE = os.getenv('RSS_ALLOW_LIVE', 'false').lower() in ('true', '1', 'yes')
RSS_TOPIC_PER_FEED = os.getenv('RSS_TOPIC_PER_FEED', 'true').lower() in ('true', '1', 'yes')
RSS_ARCHIVE_CHAT_ID = os.getenv('RSS_ARCHIVE_CHAT_ID') or None
RSS_ARCHIVE_FORUM_CHAT_ID = os.getenv('RSS_ARCHIVE_FORUM_CHAT_ID') or None
RSS_MAX_RETRIES = int(os.getenv('RSS_MAX_RETRIES', '0'))
RSS_RETRY_BASE_SECONDS = int(os.getenv('RSS_RETRY_BASE_SECONDS', '900'))
RSS_RETRY_MAX_DELAY_SECONDS = int(os.getenv('RSS_RETRY_MAX_DELAY_SECONDS', '21600'))
RSS_LIVE_RECHECK_SECONDS = int(os.getenv('RSS_LIVE_RECHECK_SECONDS', '900'))
RSS_BOT_PAUSE_SECONDS = int(os.getenv('RSS_BOT_PAUSE_SECONDS', '3600'))
RSS_LIVE_MAX_AGE_DAYS = int(os.getenv('RSS_LIVE_MAX_AGE_DAYS', '7'))
RSS_RETRY_MAX_AGE_DAYS = int(os.getenv('RSS_RETRY_MAX_AGE_DAYS', '30'))
RSS_MAX_RETRIES_PER_POLL = int(os.getenv('RSS_MAX_RETRIES_PER_POLL', '3'))

# --- notube.cc Download ---
NOTUBE_COOKIES_FILE = os.getenv('NOTUBE_COOKIES_FILE') or '/app/ytdlp/notube_cookies.txt'
if not os.path.exists(NOTUBE_COOKIES_FILE):
    _local_notube_cookies = os.path.join(
        os.path.dirname(os.path.abspath(__file__)), 'ytdlp', 'notube_cookies.txt'
    )
    if os.path.exists(_local_notube_cookies):
        NOTUBE_COOKIES_FILE = _local_notube_cookies
NOTUBE_COOKIE = os.getenv('NOTUBE_COOKIE', '').strip() or None
NOTUBE_FORMAT = os.getenv('NOTUBE_FORMAT', 'auto').strip() or 'auto'
NOTUBE_LANG = os.getenv('NOTUBE_LANG', 'de').strip() or 'de'
NOTUBE_SERVERS = os.getenv('NOTUBE_SERVERS', '40-76').strip() or '40-76'
NOTUBE_REQUEST_TIMEOUT = int(os.getenv('NOTUBE_REQUEST_TIMEOUT', '3600'))
NOTUBE_INACTIVITY_TIMEOUT = int(
    os.getenv('NOTUBE_INACTIVITY_TIMEOUT', str(DOWNLOAD_INACTIVITY_TIMEOUT))
)
NOTUBE_PROXY = os.getenv('NOTUBE_PROXY', '').strip() or None
NOTUBE_CAPTCHA_PROVIDER = os.getenv('NOTUBE_CAPTCHA_PROVIDER', '').strip() or None
NOTUBE_CAPTCHA_API_KEY = os.getenv('NOTUBE_CAPTCHA_API_KEY', '').strip() or None

# --- n8n Workflows (Dashboard-Buttons) ---
def parse_n8n_webhooks(raw: str) -> dict[str, str]:
    """Liest 'name=url,name=url' in ein Dict name -> Webhook-URL."""
    hooks = {}
    for entry in (raw or '').replace('\n', ',').split(','):
        entry = entry.strip()
        if not entry or '=' not in entry:
            continue
        name, url = entry.split('=', 1)
        name, url = name.strip(), url.strip()
        if name and url:
            hooks[name] = url
    return hooks

N8N_WEBHOOKS = parse_n8n_webhooks(os.getenv('N8N_WEBHOOKS', ''))
N8N_WEBHOOK_TIMEOUT = max(1, int(os.getenv('N8N_WEBHOOK_TIMEOUT', '10')))
N8N_TRIGGER_COOLDOWN = max(0, int(os.getenv('N8N_TRIGGER_COOLDOWN', '10')))

# --- Persistenter Job-State ---
STATE_DIR = os.getenv('STATE_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'state')
JOB_STORE = JobStore(
    STATE_DIR,
    done_ttl_days=int(os.getenv('JOB_DONE_TTL_DAYS', '14')),
    stale_days=int(os.getenv('JOB_STALE_DAYS', '3')),
    failed_ttl_days=int(os.getenv('JOB_FAILED_TTL_DAYS', '30')),
)

logger.info(f"Konfiguration geladen (API_ID: {API_ID}, Default Chat: {DEFAULT_CHAT_ID}, Forum Chat: {DEFAULT_FORUM_CHAT_ID}, Drop Author: {FORWARD_DROP_AUTHOR}, Split-Schwelle: 1.8 GB, Zielgröße: 1.4 GB, Parallele Upload-Worker: {PARALLEL_WORKERS}, FFmpeg-Threads: {FFMPEG_THREADS}, Erlaubte Dashboard-User: {ALLOWED_DASHBOARD_USERS}, Interne API-Auth: {'aktiv' if INTERNAL_API_TOKEN else 'deaktiviert (INTERNAL_API_TOKEN leer)'}, Inaktivitäts-Timeout: {DOWNLOAD_INACTIVITY_TIMEOUT}s)")

PLATFORM_ICONS = {
    'tiktok': '📱 TikTok',
    'twitch': '🟣 Twitch',
    'kick': '🟢 Kick',
    'youtube': '🔴 YouTube',
    'x': '✖️ X (Twitter)',
    'twitter': '✖️ X (Twitter)',
    'instagram': '📸 Instagram',
    'facebook': '📘 Facebook',
    'vimeo': '🎬 Vimeo',
    'reddit': '👽 Reddit',
    'streamable': '🎞 Streamable',
    'odysee': '▶️ Odysee',
    'rumble': '🟩 Rumble',
    'bitchute': '📼 BitChute',
    'dailymotion': '📺 Dailymotion',
    'vk': '🇷🇺 VK',
    'bilibili': '📺 Bilibili',
}

def escape_html(value) -> str:
    return html.escape(str(value or ''), quote=False)

def format_duration_seconds(seconds) -> str:
    try:
        total = int(float(seconds))
    except (TypeError, ValueError):
        return "N/A"
    if total <= 0:
        return "N/A"
    hours, rest = divmod(total, 3600)
    minutes, secs = divmod(rest, 60)
    if hours:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes}:{secs:02d}"

class JobCancelled(Exception):
    """Wird an kooperativen Abbruchpunkten geworfen, wenn ein Job abgebrochen wird."""


class BotState:
    def __init__(self):
        self.upload_lock = asyncio.Lock()
        self.waiting_count = 0
        self.telegram_client: TelegramClient | None = None
        self.bot_username: str = ""
        self.user_client: TelegramClient | None = None
        self.user_upload_enabled: bool = False
        self.user_is_premium: bool = False
        self.user_display_name: str = ""
        self.active_job: dict | None = None
        self.waiting_queue: list[dict] = []
        self.history: collections.deque = collections.deque(maxlen=30)
        self.log_buffer: collections.deque = collections.deque(maxlen=60)
        self.pending_auth: dict = {}
        self.active_sessions: dict = {}
        self.n8n_last_trigger: dict[str, float] = {}
        self.job_running: set[str] = set()
        self.job_events: dict[str, asyncio.Event] = {}
        self.job_tasks: dict[str, asyncio.Task] = {}
        self.job_active: set[str] = set()
        self.job_cancel_requested: dict[str, float] = {}
        self.job_cancel_timers: dict[str, asyncio.Task] = {}
        self.cancelled_jobs: dict[str, float] = {}
        self.alert_cooldowns: dict[str, float] = {}
        self.shutting_down: bool = False
        self._state_io_lock = threading.Lock()
        self.sessions_file: str | None = None
        self.cancelled_file: str | None = None

    def configure_persistence(self, state_dir: str) -> None:
        self.sessions_file = os.path.join(state_dir, "sessions.json")
        self.cancelled_file = os.path.join(state_dir, "cancelled_jobs.json")
        self.load_persistent_state()

    def _read_json_file(self, path: str | None) -> dict:
        if not path:
            return {}
        try:
            with open(path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            return data if isinstance(data, dict) else {}
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            return {}

    def _write_json_atomic(self, path: str, payload: str, mode: int | None = None) -> None:
        tmp_path = f"{path}.tmp"
        with self._state_io_lock:
            parent = os.path.dirname(path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            if mode is not None:
                try:
                    os.chmod(tmp_path, mode)
                except OSError:
                    pass
            os.replace(tmp_path, path)

    def _prune_sessions(self) -> bool:
        now = time.time()
        changed = False
        max_expires = now + DASHBOARD_SESSION_TTL_SECONDS
        for sid, info in list(self.active_sessions.items()):
            if not isinstance(info, dict):
                self.active_sessions.pop(sid, None)
                changed = True
                continue
            try:
                expires_at = float(info.get("expires_at", 0))
            except (TypeError, ValueError):
                expires_at = 0.0
            created_raw = info.get("created_at")
            if created_raw is not None:
                try:
                    created_at = float(created_raw)
                except (TypeError, ValueError):
                    created_at = 0.0
                if created_at <= 0 or (now - created_at) >= DASHBOARD_SESSION_TTL_SECONDS:
                    self.active_sessions.pop(sid, None)
                    changed = True
                    continue
                hard_cap = created_at + DASHBOARD_SESSION_TTL_SECONDS
                if expires_at > hard_cap:
                    info["expires_at"] = hard_cap
                    expires_at = hard_cap
                    changed = True
            elif expires_at > max_expires:
                # Alt-Sessions ohne created_at auf max. 24h ab jetzt deckeln
                info["created_at"] = now
                info["expires_at"] = max_expires
                expires_at = max_expires
                changed = True
            if expires_at <= now:
                self.active_sessions.pop(sid, None)
                changed = True
        return changed

    def _prune_cancelled_jobs(self) -> bool:
        now = time.time()
        removed = False
        for old_key, ts in list(self.cancelled_jobs.items()):
            try:
                marker_ts = float(ts)
            except (TypeError, ValueError):
                marker_ts = 0.0
            if now - marker_ts > CANCELLED_MARKER_TTL:
                self.cancelled_jobs.pop(old_key, None)
                removed = True
        return removed

    def load_persistent_state(self) -> None:
        sessions_raw = self._read_json_file(self.sessions_file)
        if sessions_raw:
            self.active_sessions = {
                str(sid): info
                for sid, info in sessions_raw.items()
                if isinstance(info, dict)
            }
            if self._prune_sessions():
                self.save_sessions()
        cancelled_raw = self._read_json_file(self.cancelled_file)
        if cancelled_raw:
            loaded_cancelled: dict[str, float] = {}
            for key, ts in cancelled_raw.items():
                try:
                    loaded_cancelled[str(key)] = float(ts)
                except (TypeError, ValueError):
                    continue
            self.cancelled_jobs = loaded_cancelled
            if self._prune_cancelled_jobs():
                self.save_cancelled_jobs()

    def save_sessions(self) -> None:
        if not self.sessions_file:
            return
        self._prune_sessions()
        payload = json.dumps(self.active_sessions, ensure_ascii=False)
        try:
            self._write_json_atomic(self.sessions_file, payload, mode=0o600)
        except OSError as exc:
            logger.warning(f"Konnte Dashboard-Sessions nicht speichern: {exc}")

    async def asave_sessions(self) -> None:
        if not self.sessions_file:
            return
        self._prune_sessions()
        payload = json.dumps(self.active_sessions, ensure_ascii=False)
        try:
            await asyncio.to_thread(self._write_json_atomic, self.sessions_file, payload, 0o600)
        except OSError as exc:
            logger.warning(f"Konnte Dashboard-Sessions nicht speichern: {exc}")

    def save_cancelled_jobs(self) -> None:
        if not self.cancelled_file:
            return
        self._prune_cancelled_jobs()
        payload = json.dumps(self.cancelled_jobs, ensure_ascii=False)
        try:
            self._write_json_atomic(self.cancelled_file, payload)
        except OSError as exc:
            logger.warning(f"Konnte Abbruch-Marker nicht speichern: {exc}")

    async def asave_cancelled_jobs(self) -> None:
        if not self.cancelled_file:
            return
        self._prune_cancelled_jobs()
        payload = json.dumps(self.cancelled_jobs, ensure_ascii=False)
        try:
            await asyncio.to_thread(self._write_json_atomic, self.cancelled_file, payload)
        except OSError as exc:
            logger.warning(f"Konnte Abbruch-Marker nicht speichern: {exc}")

state = BotState()

CANCEL_FORCE_AFTER = float(os.getenv('JOB_CANCEL_FORCE_AFTER_SECONDS', '30'))
CANCELLED_MARKER_TTL = 3600.0


def is_cancel_requested(key: str) -> bool:
    return key in state.job_cancel_requested


def raise_if_cancelled(key: str) -> None:
    if key in state.job_cancel_requested:
        raise JobCancelled("Job wurde manuell abgebrochen.")


async def send_cookie_alert(alert_key: str, title: str, details: str = "") -> bool:
    """Sendet eine deduplizierte Telegram-Warnung bei Cookie-/Auth-Fehlern."""
    now = time.time()
    last_sent = state.alert_cooldowns.get(alert_key, 0.0)
    if now - last_sent < ALERT_COOLDOWN_SECONDS:
        return False
    if state.telegram_client is None:
        return False

    targets = (
        [ALERT_CHAT_ID]
        if ALERT_CHAT_ID
        else [u.strip() for u in ALLOWED_DASHBOARD_USERS.split(',') if u.strip()]
    )
    if not targets:
        return False

    state.alert_cooldowns[alert_key] = now
    msg = f"⚠️ <b>{escape_html(title)}</b>"
    if details:
        msg += f"\n\n<code>{escape_html(str(details)[:600])}</code>"

    sent_any = False
    for target in targets:
        try:
            ref = int(target) if str(target).lstrip('-').isdigit() else target
            await state.telegram_client.send_message(ref, msg, parse_mode='html')
            sent_any = True
        except Exception as exc:
            logger.warning(f"Konnte Cookie-Alert an '{target}' nicht senden: {exc}")
    return sent_any


def get_upload_client() -> TelegramClient | None:
    """Gibt den aktiven Upload-Client zurück (Premium User-Client falls aktiv, sonst Bot-Client)."""
    if state.user_upload_enabled and state.user_client is not None:
        return state.user_client
    return state.telegram_client


def get_split_limits() -> tuple[int, int]:
    """Liefert (split_threshold_bytes, target_part_size_bytes) passend zum aktiven Upload-Client."""
    if state.user_upload_enabled:
        threshold = PREMIUM_SPLIT_THRESHOLD_BYTES
        target = PREMIUM_TARGET_PART_SIZE_BYTES
    else:
        threshold = BOT_SPLIT_THRESHOLD_BYTES
        target = BOT_TARGET_PART_SIZE_BYTES

    if UPLOAD_SPLIT_THRESHOLD_GB_RAW:
        try:
            custom_threshold = int(float(UPLOAD_SPLIT_THRESHOLD_GB_RAW) * 1024 * 1024 * 1024)
            if custom_threshold > 0:
                threshold = custom_threshold if state.user_upload_enabled else min(custom_threshold, BOT_SPLIT_THRESHOLD_BYTES)
        except ValueError:
            pass

    if UPLOAD_TARGET_PART_GB_RAW:
        try:
            custom_target = int(float(UPLOAD_TARGET_PART_GB_RAW) * 1024 * 1024 * 1024)
            if custom_target > 0:
                target = min(custom_target, threshold)
        except ValueError:
            pass

    return threshold, target


def remember_cancelled(key: str, persist: bool = True) -> None:
    now = time.time()
    state._prune_cancelled_jobs()
    for old_key, ts in list(state.job_cancel_requested.items()):
        if now - ts > CANCELLED_MARKER_TTL:
            del state.job_cancel_requested[old_key]
    state.cancelled_jobs[key] = now
    if persist:
        state.save_cancelled_jobs()


async def _force_cancel_later(key: str) -> None:
    """Safety-Net: bricht auch blockierte Await-Punkte nach einer Gnadenfrist ab."""
    try:
        await asyncio.sleep(CANCEL_FORCE_AFTER)
        task = state.job_tasks.get(key)
        if task is not None and not task.done() and key in state.job_active:
            logger.warning(
                f"[{key}] Kooperativer Abbruch hat nach {CANCEL_FORCE_AFTER:.0f}s nicht gegriffen, "
                "breche Task hart ab."
            )
            task.cancel()
    except asyncio.CancelledError:
        pass


def request_job_cancel(key: str) -> str:
    """Fordert den Abbruch eines laufenden oder wartenden Jobs an.

    Wartende Jobs werden direkt gecancelt (sie halten noch keine Ressourcen),
    laufende Jobs kooperativ ueber Checkpoints plus Gnadenfrist.
    """
    if is_cancel_requested(key):
        return "already_requested"

    task = state.job_tasks.get(key)
    if task is None:
        record = JOB_STORE.get(key)
        if record is not None:
            JOB_STORE.complete(key, remember=False)
            remember_cancelled(key)
            return "cancelled"
        return "not_found"

    state.job_cancel_requested[key] = time.time()
    if state.active_job and state.active_job.get("key") == key:
        state.active_job["stage_label"] = "Abbruch angefordert…"
        state.active_job["stage"] = "cancelling"

    if key in state.job_active:
        logger.info(f"[{key}] Abbruch angefordert (Job laeuft).")
        timer = asyncio.create_task(_force_cancel_later(key))
        state.job_cancel_timers[key] = timer
    else:
        logger.info(f"[{key}] Abbruch angefordert (Job wartet in der Queue).")
        task.cancel()
    return "cancelling"


def resolve_job_key(key: str | None, job_id: str | None) -> str | None:
    if key:
        return key
    if not job_id:
        return None
    for candidate in list(state.job_tasks):
        record = JOB_STORE.get(candidate)
        if record and str(record.get("job_id")) == str(job_id):
            return candidate
    for record in JOB_STORE.pending():
        if str(record.get("job_id")) == str(job_id):
            return record.get("key")
    return None

class MemoryLogHandler(logging.Handler):
    def __init__(self, buffer: collections.deque):
        super().__init__()
        self.buffer = buffer

    def emit(self, record):
        try:
            msg = self.format(record)
            self.buffer.append({
                "time": datetime.fromtimestamp(record.created).strftime("%H:%M:%S"),
                "level": record.levelname,
                "message": msg
            })
        except Exception:
            pass

mem_handler = MemoryLogHandler(state.log_buffer)
mem_handler.setFormatter(logging.Formatter('%(message)s'))
logger.addHandler(mem_handler)

async def download_file(
    url: str,
    output_path: str,
    progress_callback=None,
    inactivity_timeout: int = DOWNLOAD_INACTIVITY_TIMEOUT,
    chunk_size: int = DOWNLOAD_CHUNK_SIZE,
    cancel_check=None,
    resume: bool = True,
):
    chunk_size = max(64 * 1024, int(chunk_size))
    existing = 0
    if resume and os.path.exists(output_path):
        try:
            existing = os.path.getsize(output_path)
        except OSError:
            existing = 0
    logger.info(
        f"Starte Download von: {url[:80]}... nach {output_path} "
        f"(Inaktivitäts-Timeout: {inactivity_timeout}s, Chunk: {chunk_size // 1024} KB"
        f"{f', Resume ab {existing} Bytes' if existing else ''})"
    )
    timeout = ClientTimeout(total=None, sock_read=inactivity_timeout, sock_connect=30)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
        "Accept": "*/*",
        "Accept-Encoding": "identity",
        "Connection": "keep-alive"
    }
    if existing > 0:
        headers["Range"] = f"bytes={existing}-"

    def _content_range_total(value: str) -> int:
        try:
            return int(str(value).rsplit("/", 1)[1])
        except (ValueError, IndexError, TypeError):
            return 0

    try:
        async with ClientSession(timeout=timeout, read_bufsize=chunk_size) as session:
            async with session.get(url, headers=headers) as response:
                if response.status == 416 and existing:
                    total = _content_range_total(response.headers.get("Content-Range", ""))
                    if total and existing >= total:
                        logger.info(
                            f"Download bereits vollständig ({existing} Bytes), kein erneuter Transfer nötig."
                        )
                        return
                    # Ungültiger Range-Zustand: Teildatei verwerfen, damit der
                    # nächste Versuch sauber bei 0 beginnt.
                    try:
                        os.remove(output_path)
                    except OSError:
                        pass
                    raise ClientPayloadError(
                        "Range-Request wurde abgelehnt (HTTP 416), Teildownload verworfen."
                    )

                if response.status == 206 and existing:
                    content_range = response.headers.get("Content-Range", "")
                    match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", content_range)
                    if match and int(match.group(1)) != existing:
                        try:
                            os.remove(output_path)
                        except OSError:
                            pass
                        raise ClientPayloadError(
                            "Range-Antwort passt nicht zum vorhandenen Teildownload, starte neu."
                        )
                    total_size = _content_range_total(content_range)
                    if not total_size:
                        total_size = existing + int(response.headers.get('Content-Length', 0) or 0)
                    mode = "ab"
                    downloaded = existing
                elif response.status == 200:
                    if existing:
                        logger.info(
                            "Server unterstützt kein Resume, Download startet von vorne."
                        )
                    total_size = int(response.headers.get('Content-Length', 0))
                    mode = "wb"
                    downloaded = 0
                else:
                    raise Exception(f"Download fehlgeschlagen mit HTTP {response.status}")

                last_logged_mb = downloaded // (100 * 1024 * 1024)
                with open(output_path, mode) as f:
                    while True:
                        if cancel_check:
                            cancel_check()
                        try:
                            chunk = await asyncio.wait_for(response.content.read(chunk_size), timeout=float(inactivity_timeout))
                        except (asyncio.TimeoutError, TimeoutError):
                            raise asyncio.TimeoutError(f"Inaktivitäts-Timeout: Seit {inactivity_timeout} Sekunden wurden keine Daten empfangen.")

                        if not chunk:
                            break

                        await asyncio.to_thread(f.write, chunk)
                        downloaded += len(chunk)
                        if progress_callback:
                            progress_callback(downloaded, total_size)
                        mb = downloaded // (100 * 1024 * 1024)
                        if mb > last_logged_mb:
                            last_logged_mb = mb
                            pct = f" ({round(downloaded / total_size * 100)}%)" if total_size else ""
                            logger.info(f"Download Fortschritt: {round(downloaded / (1024*1024))} MB{pct}")

                if total_size and downloaded < total_size:
                    raise ClientPayloadError(
                        f"Unvollständige Übertragung: {downloaded} von {total_size} Bytes empfangen."
                    )

                logger.info(f"Download fertig: {downloaded} Bytes heruntergeladen ({round(downloaded/1024/1024, 1)} MB).")

    except (ClientError, asyncio.TimeoutError, TimeoutError, OSError) as e:
        logger.error(f"Download fehlgeschlagen ({type(e).__name__}: {e})")
        raise


def sanitize_cookie(raw_cookie: str | None) -> str | None:
    if not raw_cookie:
        return None
    cookie_str = str(raw_cookie).strip()
    if cookie_str.lower().startswith("cookie:"):
        cookie_str = cookie_str[7:].strip()
    # Ersetze CRLF und Zeilenumbrüche durch Semikolon-Trennung für gültiges Cookie-Header-Format
    cookie_str = re.sub(r'[\r\n]+', '; ', cookie_str)
    # Entferne verbleibende ASCII-Steuerzeichen (< 32 und 127)
    cookie_str = re.sub(r'[\x00-\x1f\x7f]', '', cookie_str).strip()
    # Mehrfache Semikolons/Leerzeichen bereinigen
    cookie_str = re.sub(r';\s*;+', ';', cookie_str).strip('; ')
    return cookie_str if cookie_str else None

def format_recorded_at(date_str: str | None) -> str | None:
    if not date_str or str(date_str).strip() in ("", "N/A", "None"):
        return None
    try:
        cleaned = str(date_str).replace('Z', '').split('+')[0].strip()
        for fmt in ("%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%d"):
            try:
                dt = datetime.strptime(cleaned, fmt)
                return dt.strftime("%d.%m.%Y, %H:%M Uhr")
            except ValueError:
                pass
        return str(date_str)
    except Exception:
        return str(date_str)

def parse_duration_str(d_str: str) -> float | None:
    if not d_str or d_str == "N/A":
        return None
    try:
        parts = [float(p) for p in d_str.strip().split(':')]
        if len(parts) == 3:
            return parts[0] * 3600 + parts[1] * 60 + parts[2]
        elif len(parts) == 2:
            return parts[0] * 60 + parts[1]
    except Exception:
        pass
    return None

async def get_video_duration(file_path: str) -> float | None:
    meta = await get_video_metadata(file_path)
    dur = meta.get("duration", 0.0)
    return dur if dur > 0 else None

async def run_ffmpeg_segment(
    file_path: str,
    output_pattern: str,
    segment_time: float,
    job_id: str,
    cancel_check=None,
) -> list[str]:
    cmd = [
        "ffmpeg",
        "-threads", str(FFMPEG_THREADS),
        "-y",
        "-i", file_path,
        "-c", "copy",
        "-map", "0",
        "-f", "segment",
        "-segment_time", f"{segment_time:.2f}",
        "-reset_timestamps", "1",
        output_pattern
    ]
    logger.info(f"[{job_id}] Starte ffmpeg-Segmentierung mit segment_time={segment_time:.1f}s...")
    proc = await asyncio.create_subprocess_exec(
        *cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE
    )
    stdout_task = asyncio.create_task(proc.stdout.read())
    stderr_task = asyncio.create_task(proc.stderr.read())
    try:
        while proc.returncode is None:
            try:
                await asyncio.wait_for(proc.wait(), timeout=1.0)
            except asyncio.TimeoutError:
                if cancel_check:
                    cancel_check()
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        await asyncio.gather(stdout_task, stderr_task, return_exceptions=True)
        await proc.wait()
        raise

    stdout = await stdout_task
    stderr = await stderr_task
    if proc.returncode != 0:
        err_msg = stderr.decode('utf-8', errors='ignore')
        logger.error(f"[{job_id}] ffmpeg-Fehler: {err_msg}")
        raise Exception(f"Video-Aufteilung fehlgeschlagen: {err_msg[:200]}")
    
    glob_pattern = output_pattern.replace("%03d", "*")
    parts = sorted(glob.glob(glob_pattern))
    return parts

async def split_video_to_parts(
    input_file: str,
    job_dir: str,
    job_id: str,
    initial_duration: float | None = None,
    cancel_check=None,
    split_threshold_bytes: int | None = None,
    target_part_size_bytes: int | None = None,
) -> list[str]:
    """
    Teilt ein Video deterministisch und robust so auf, dass JEDER resultierende Teil
    garantiert unter split_threshold_bytes liegt.
    Verwendet eine iterative Queue mit isolierten Unterordnern pro Split-Schritt,
    um Namenskollisionen, unvollständige Splits und Endlosschleifen auszuschließen.
    """
    default_threshold, default_target = get_split_limits()
    threshold_bytes = split_threshold_bytes if split_threshold_bytes is not None else default_threshold
    target_bytes = target_part_size_bytes if target_part_size_bytes is not None else default_target

    total_size = os.path.getsize(input_file)
    if total_size <= threshold_bytes:
        return [input_file]

    queue = [input_file]
    verified_parts: list[str] = []
    split_step = 0
    max_total_steps = 40

    while queue and split_step < max_total_steps:
        if cancel_check:
            cancel_check()
        current_file = queue.pop(0)

        if not os.path.exists(current_file):
            logger.warning(f"[{job_id}] Teil nicht gefunden: {current_file}, überspringe...")
            continue

        current_size = os.path.getsize(current_file)
        if current_size <= threshold_bytes:
            verified_parts.append(current_file)
            continue

        split_step += 1
        current_mb = round(current_size / (1024 * 1024), 1)
        threshold_gb = round(threshold_bytes / (1024 * 1024 * 1024), 2)
        logger.info(f"[{job_id}] Datei/Teil {os.path.basename(current_file)} ({current_mb} MB) überschreitet {threshold_gb} GiB Limit (Schritt {split_step})...")

        part_dur = await get_video_duration(current_file)
        if not part_dur or part_dur <= 0:
            if current_file == input_file and initial_duration and initial_duration > 0:
                part_dur = initial_duration
            else:
                estimated_sec = (current_size * 8) / (3 * 1024 * 1024)
                part_dur = max(60.0, estimated_sec)
                logger.info(f"[{job_id}] Dauer nicht direkt lesbar, geschätzt: ~{part_dur:.1f}s")

        sub_count = max(2, math.ceil(current_size / target_bytes))
        segment_time = part_dur / sub_count

        step_dir = os.path.join(job_dir, f"split_step_{split_step}")
        os.makedirs(step_dir, exist_ok=True)
        output_pattern = os.path.join(step_dir, "part_%03d.mp4")

        # Versuche ffmpeg-Segmentierung. Falls nur 1 Teil erzeugt wird (weil segment_time >= tatsächliche Dauer),
        # halbiere segment_time adaptiv (bis zu 4 Versuche)
        new_parts = []
        attempt = 0
        current_seg_time = segment_time

        while attempt < 4:
            attempt += 1
            new_parts = await run_ffmpeg_segment(current_file, output_pattern, current_seg_time, job_id, cancel_check=cancel_check)

            if len(new_parts) > 1:
                break

            logger.warning(
                f"[{job_id}] ffmpeg erzeugte nur {len(new_parts)} Teil(e) mit segment_time={current_seg_time:.1f}s. "
                f"Halbiere segment_time für Versuch {attempt + 1}..."
            )

            for p in new_parts:
                try:
                    os.remove(p)
                except Exception:
                    pass

            current_seg_time = max(30.0, current_seg_time / 2)

        if len(new_parts) <= 1:
            logger.error(f"[{job_id}] Konnte Teil {current_file} trotz mehrerer Versuche nicht aufteilen!")
            if new_parts:
                verified_parts.extend(new_parts)
            else:
                verified_parts.append(current_file)
            continue

        # Lösche die übergeordnete Zwischendatei (wenn es nicht die originale input_file ist)
        if current_file != input_file:
            try:
                os.remove(current_file)
            except Exception as e:
                logger.warning(f"[{job_id}] Konnte temporäre Zwischendatei {current_file} nicht löschen: {e}")

        # Neue Teile vorne in die Queue einfügen, um die chronologische Reihenfolge zu bewahren
        queue = new_parts + queue

    if split_step >= max_total_steps and queue:
        logger.warning(f"[{job_id}] Maximale Split-Schritte ({max_total_steps}) erreicht! Verbleibende Queue wird übernommen.")
        verified_parts.extend(queue)

    return verified_parts

async def process_job(data: dict, job_key: str | None = None) -> tuple[dict, int]:
    """Verarbeitet einen Download-/Upload-Job.

    Wird sowohl von ``/upload`` (n8n) als auch vom RSS-Archiv aufgerufen und
    serialisiert alle Uploads über ``state.upload_lock``. Der Fortschritt wird
    in ``JOB_STORE`` festgehalten, damit ein Neustart den Job fortsetzen kann.
    """
    download_url = data.get("download_url")
    if not download_url:
        return {"error": "Missing download_url"}, 400

    key = job_key or JOB_STORE.key_for(data)
    if key in state.job_running:
        return {"status": "duplicate", "key": key, "message": "Job laeuft bereits."}, 202

    task = asyncio.current_task()
    if task is not None:
        state.job_tasks[key] = task
    # Marker eines frueheren Abbruchs entfernen, damit ein erneuter Upload startet.
    state.job_cancel_requested.pop(key, None)
    if state.cancelled_jobs.pop(key, None) is not None:
        await state.asave_cancelled_jobs()

    recording_id = str(data.get("recording_id", ""))
    job_id = recording_id or str(uuid.uuid4())[:8]

    record = JOB_STORE.get(key)
    if record is None:
        record = await JOB_STORE.acreate(key, data, job_id)
    else:
        job_id = record.get("job_id") or job_id
        data = {**record.get("payload", {}), **data}
        logger.info(
            f"[{job_id}] Setze gespeicherten Job fort "
            f"(Status: {record.get('status')}, Stage: {record.get('stage')}, "
            f"Versuche: {record.get('attempts')})."
        )

    state.job_running.add(key)
    state.job_events.setdefault(key, asyncio.Event())

    streamer = data.get("streamer", "Unbekannt")
    title = data.get("title", "Livestream Recording")
    source = str(data.get("source") or "streamrecorder")
    use_rss_downloader = bool(
        data.get("download_backend") == "notube" or data.get("use_ytdlp")
    )
    source_url = data.get("source_url")

    job_info = {
        "key": key,
        "job_id": job_id,
        "streamer": streamer,
        "title": title,
        "source": source,
        "queued_at": datetime.now().strftime("%H:%M:%S")
    }
    state.waiting_queue.append(job_info)
    state.waiting_count += 1
    in_queue = True
    logger.info(f"[{job_id}] Request eingereiht ({streamer} - '{title}', Quelle: {source}). Wartende Jobs: {state.waiting_count}.")

    job_dir = record.get("job_dir") or JOB_STORE.job_dir_for(key)
    os.makedirs(job_dir, exist_ok=True)
    temp_video = record.get("video_path") or os.path.join(job_dir, f"stream_{job_id}.mp4")
    temp_thumb = os.path.join(job_dir, f"thumb_{job_id}.jpg") if data.get("thumbnail_url") else None
    platform = str(data.get("platform") or "").lower()
    actual_size_mb = 0
    uploaded_message_ids = list(record.get("uploaded_message_ids") or [])
    keep_files = False
    chat_id = DEFAULT_CHAT_ID
    topic_title = data.get("topic_name") or streamer or "Allgemein"
    cancel_check = lambda: raise_if_cancelled(key)

    async def finish_cancelled(reason: str) -> None:
        """Raeumt einen abgebrochenen Job auf und entfernt bereits gesendete Teile."""
        timer = state.job_cancel_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        remember_cancelled(key, persist=False)
        await state.asave_cancelled_jobs()

        deleted = 0
        delete_client = get_upload_client() or state.telegram_client
        if uploaded_message_ids and delete_client is not None:
            target_chat = chat_id
            try:
                target_chat = int(chat_id)
            except (TypeError, ValueError):
                pass
            try:
                await delete_client.delete_messages(target_chat, uploaded_message_ids)
                deleted = len(uploaded_message_ids)
                logger.info(
                    f"[{job_id}] {deleted} bereits gesendete Telegram-Teile gelöscht."
                )
            except Exception as delete_err:
                if state.telegram_client is not None and delete_client is not state.telegram_client:
                    try:
                        await state.telegram_client.delete_messages(target_chat, uploaded_message_ids)
                        deleted = len(uploaded_message_ids)
                        logger.info(
                            f"[{job_id}] {deleted} bereits gesendete Telegram-Teile per Bot-Fallback gelöscht."
                        )
                    except Exception as fallback_err:
                        logger.warning(
                            f"[{job_id}] Konnte gesendete Telegram-Teile nicht löschen: {fallback_err}"
                        )
                else:
                    logger.warning(
                        f"[{job_id}] Konnte gesendete Telegram-Teile nicht löschen: {delete_err}"
                    )

        state.history.appendleft({
            "job_id": job_id,
            "streamer": streamer,
            "title": title,
            "platform": platform,
            "source": source,
            "parts": len(uploaded_message_ids),
            "total_size_mb": actual_size_mb,
            "topic_id": None,
            "topic_name": topic_title,
            "status": "cancelled",
            "error": reason,
            "finished_at": datetime.now().strftime("%d.%m.%Y %H:%M:%S")
        })
        if state.active_job and state.active_job.get("key") == key:
            state.active_job = None

        try:
            await JOB_STORE.acomplete(key, remember=False)
        except Exception as store_err:
            logger.warning(f"[{job_id}] Konnte Job-State nach Abbruch nicht aufräumen: {store_err}")
        logger.info(f"[{job_id}] Job abgebrochen: {reason}")

    try:
        async with state.upload_lock:
            in_queue = False
            state.waiting_count -= 1
            if job_info in state.waiting_queue:
                state.waiting_queue.remove(job_info)

            state.job_active.add(key)
            logger.info(f"[{job_id}] Bearbeitung gestartet! (Verbleibend in Queue: {state.waiting_count})")

            record = await JOB_STORE.amark_running(key)
            saved_parts = record.get("parts") or []
            need_download = not (
                record.get("downloaded")
                and os.path.exists(temp_video)
                and os.path.getsize(temp_video) == int(record.get("downloaded_size") or 0)
            )
            if not need_download:
                logger.info(f"[{job_id}] Download-Datei bereits vorhanden, ueberspringe Download.")
                await JOB_STORE.aupdate(key, stage="splitting")

            raw_chat_id = data.get("chat_id", DEFAULT_CHAT_ID)
            try:
                chat_id = int(raw_chat_id)
            except (ValueError, TypeError):
                chat_id = raw_chat_id

            raw_forum_chat_id = data.get("forum_chat_id", DEFAULT_FORUM_CHAT_ID)
            forum_chat_id = None
            if raw_forum_chat_id:
                try:
                    forum_chat_id = int(raw_forum_chat_id)
                except (ValueError, TypeError):
                    forum_chat_id = raw_forum_chat_id

            duration = data.get("duration", "N/A")
            filesize_mb = data.get("filesize_mb", "N/A")
            thumbnail_url = data.get("thumbnail_url")
            category = data.get("category", "")
            max_viewers = data.get("max_viewers")
            avg_viewers = data.get("avg_viewers")
            deletion_time = data.get("deletion_time", "")
            recorded_at = data.get("recorded_at", "")
            formatted_date = format_recorded_at(recorded_at)
            download_label = "Download aus RSS-Feed" if source == "rss" else "Download von Streamrecorder"

            state.active_job = {
                "key": key,
                "job_id": job_id,
                "streamer": streamer,
                "title": title,
                "platform": platform,
                "source": source,
                "stage": "downloading",
                "stage_label": download_label,
                "pct": 0,
                "bytes_done": 0,
                "bytes_total": 0,
                "current_part": 0,
                "total_parts": 0,
                "part_name": "",
                "speed_mbps": 0.0,
                "eta_seconds": None,
                "started_at": datetime.now().strftime("%H:%M:%S")
            }

            # 1. Thumbnail vorab laden (falls nicht bereits vorhanden)
            if thumbnail_url and not (temp_thumb and os.path.exists(temp_thumb)):
                try:
                    await download_file(thumbnail_url, temp_thumb, inactivity_timeout=30, cancel_check=cancel_check, resume=False)
                    logger.info(f"[{job_id}] Thumbnail erfolgreich geladen.")
                except JobCancelled:
                    raise
                except Exception as e:
                    logger.warning(f"[{job_id}] Thumbnail konnte nicht geladen werden, fahre ohne fort: {e}")
                    temp_thumb = None

            # 2. Video herunterladen oder gespeicherte Datei wiederverwenden
            if need_download:
                last_dl_report_time = 0.0
                def dl_progress(done, total):
                    nonlocal last_dl_report_time
                    raise_if_cancelled(key)
                    now = time.time()
                    if now - last_dl_report_time < 0.5 and done < total:
                        return
                    last_dl_report_time = now
                    if state.active_job:
                        state.active_job['bytes_done'] = done
                        state.active_job['bytes_total'] = total
                        state.active_job['pct'] = min(100, int(done / total * 100)) if total else 0
                        state.active_job['stage'] = 'downloading'
                        state.active_job['stage_label'] = download_label

                try:
                    if use_rss_downloader:
                        if state.active_job:
                            state.active_job['stage_label'] = "Download (notube)"
                        temp_video = await rss_archiver.download_video(
                            download_url,
                            os.path.join(job_dir, f"stream_{job_id}"),
                            progress_callback=dl_progress,
                            cancel_check=cancel_check,
                        )
                        logger.info(f"[{job_id}] notube-Download abgeschlossen: {os.path.basename(temp_video)}")
                    else:
                        await download_file(download_url, temp_video, progress_callback=dl_progress, inactivity_timeout=DOWNLOAD_INACTIVITY_TIMEOUT, cancel_check=cancel_check)
                except JobCancelled:
                    raise
                except LiveStream as live_err:
                    logger.info(f"[{job_id}] {live_err}. Item bleibt für einen späteren Versuch vorgemerkt.")
                    if state.active_job and state.active_job.get("job_id") == job_id:
                        state.active_job['stage'] = 'waiting'
                        state.active_job['stage_label'] = str(live_err)
                    await JOB_STORE.acomplete(key, status="live", remember=False)
                    return {
                        "status": "live",
                        "job_id": job_id,
                        "message": str(live_err)
                    }, 200
                except Exception as dl_err:
                    if isinstance(dl_err, NotubeChallengeError):
                        logger.warning(
                            f"[{job_id}] notube verlangt eine Cloudflare-Captcha "
                            f"({dl_err}). Download wird spaeter erneut versucht."
                        )
                        if state.active_job and state.active_job.get("job_id") == job_id:
                            state.active_job['stage'] = 'waiting'
                            state.active_job['stage_label'] = "notube-Captcha – Retry folgt"
                        keep_files = True
                        try:
                            await JOB_STORE.afail(key, str(dl_err))
                        except Exception as store_err:
                            logger.warning(
                                f"[{job_id}] Konnte Job-State nicht speichern: {store_err}"
                            )
                        return {
                            "status": "challenge",
                            "job_id": job_id,
                            "message": f"notube-Captcha erforderlich ({dl_err}).",
                        }, 200
                    if (
                        use_rss_downloader
                        and is_live_error(dl_err)
                        and not is_permanent_error(dl_err)
                        and not is_members_only_error(dl_err)
                    ):
                        logger.info(f"[{job_id}] Live/Premiere erkannt ({dl_err}). Item bleibt für einen späteren Versuch vorgemerkt.")
                        if state.active_job and state.active_job.get("job_id") == job_id:
                            state.active_job['stage'] = 'waiting'
                            state.active_job['stage_label'] = "Wartet auf Stream-Ende"
                        await JOB_STORE.acomplete(key, status="live", remember=False)
                        return {
                            "status": "live",
                            "job_id": job_id,
                            "message": str(dl_err)
                        }, 200
                    is_permanent = (
                        is_members_only_error(dl_err)
                        or is_permanent_error(dl_err)
                        or isinstance(dl_err, NotubePermanentError)
                    )
                    if is_permanent:
                        logger.warning(
                            f"[{job_id}] Download endgueltig fehlgeschlagen ({dl_err}). "
                            "Video wird uebersprungen."
                        )
                        if state.active_job and state.active_job.get("job_id") == job_id:
                            state.active_job['stage'] = 'skipped'
                            state.active_job['stage_label'] = "Übersprungen (dauerhafter Fehler)"
                        await JOB_STORE.acomplete(key, status="skipped", remember=False)
                        return {
                            "status": "skipped",
                            "permanent": True,
                            "job_id": job_id,
                            "message": f"Download endgueltig fehlgeschlagen ({dl_err})."
                        }, 200

                    # Transienter Fehler: Job-Verzeichnis behalten. notube kann
                    # nicht fortsetzen, der Range-Downloader dagegen schon.
                    err_text = str(dl_err)
                    if (
                        "streamrecorder" in str(download_url).lower()
                        and any(code in err_text for code in ("401", "403", "HTTP 401", "HTTP 403"))
                    ):
                        await send_cookie_alert(
                            f"streamrecorder:{streamer}",
                            "Streamrecorder-Cookie abgelaufen",
                            f"Streamer: {streamer}\nDownload-Fehler: {err_text[:250]}",
                        )
                    keep_files = True
                    try:
                        await JOB_STORE.afail(key, str(dl_err))
                    except Exception as store_err:
                        logger.warning(f"[{job_id}] Konnte Job-State nicht speichern: {store_err}")
                    logger.warning(
                        f"[{job_id}] Download fehlgeschlagen ({dl_err}). "
                        "Teildownload bleibt fuer den naechsten Versuch erhalten."
                    )
                    if state.active_job and state.active_job.get("job_id") == job_id:
                        state.active_job['stage'] = 'waiting'
                        is_timeout = (
                            isinstance(dl_err, (asyncio.TimeoutError, TimeoutError))
                            or 'Inaktivitäts-Timeout' in str(dl_err)
                        )
                        state.active_job['stage_label'] = (
                            f"Download-Timeout ({DOWNLOAD_INACTIVITY_TIMEOUT}s), Retry folgt"
                            if is_timeout else "Download fehlgeschlagen, Retry folgt"
                        )
                    return {
                        "status": "skipped",
                        "job_id": job_id,
                        "message": f"Download fehlgeschlagen ({dl_err}), Retry folgt."
                    }, 200

                if not os.path.exists(temp_video):
                    await JOB_STORE.acomplete(key, status="skipped", remember=False)
                    return {"status": "skipped", "job_id": job_id, "message": "Download-Datei fehlt."}, 200

                actual_size = os.path.getsize(temp_video)
                await JOB_STORE.aupdate(
                    key,
                    downloaded=True,
                    downloaded_size=actual_size,
                    video_path=temp_video,
                    stage="splitting",
                )
                logger.info(f"[{job_id}] Download abgeschlossen. Tatsächliche Größe: {round(actual_size / (1024 * 1024), 1)} MB")
            else:
                actual_size = int(record.get("downloaded_size") or os.path.getsize(temp_video))
                logger.info(f"[{job_id}] Verwende vorhandene Download-Datei ({round(actual_size / (1024 * 1024), 1)} MB).")

            actual_size_mb = round(actual_size / (1024 * 1024), 1)

            platform_label = PLATFORM_ICONS.get(platform, f"🌐 {platform.capitalize() if platform else 'Stream'}")
            clean_streamer = "".join(c for c in streamer if c.isalnum() or c in ('_', '-')).strip() or "stream"
            heading = "Neues RSS-Video" if source == "rss" else "Neues Stream-Recording"
            person_label = "Kanal" if source == "rss" else "Streamer"
            source_line = None
            if source_url:
                safe_source = html.escape(str(source_url), quote=True)
                source_line = f'🔗 <b>Quelle:</b> <a href="{safe_source}">Original</a>'
            upload_files: list[dict] = list(saved_parts)

            # 3. Aufteilung nur berechnen, wenn noch keine Teile gespeichert sind
            if upload_files and not all(os.path.exists(part.get("path", "")) for part in upload_files):
                logger.warning(f"[{job_id}] Gespeicherte Videoteile fehlen, Aufteilung wird neu erstellt.")
                upload_files = []

            upload_client = get_upload_client()
            if upload_client is None:
                raise RuntimeError("Kein aktiver Telegram-Client für Upload verfügbar.")
            split_threshold_bytes, target_part_size_bytes = get_split_limits()

            if not upload_files and actual_size > split_threshold_bytes:
                for stale_step in glob.glob(os.path.join(job_dir, "split_step_*")):
                    shutil.rmtree(stale_step, ignore_errors=True)
                duration_sec = await get_video_duration(temp_video)
                if not duration_sec:
                    duration_sec = parse_duration_to_seconds(duration)

                split_parts = await split_video_to_parts(
                    temp_video,
                    job_dir,
                    job_id,
                    initial_duration=duration_sec,
                    cancel_check=cancel_check,
                    split_threshold_bytes=split_threshold_bytes,
                    target_part_size_bytes=target_part_size_bytes,
                )
                total_parts = len(split_parts)
                logger.info(f"[{job_id}] Finale Anzahl geprüfter Video-Teile: {total_parts}")

                # Teil 1 mit allen Infos/Stats
                caption_lines = [
                    f"🎥 <b>{heading} (Teil 1/{total_parts})</b>\n",
                    f"👤 <b>{person_label}:</b> {escape_html(streamer)}",
                    f"📌 <b>Titel:</b> {escape_html(title)}"
                ]
                if category:
                    caption_lines.append(f"🎮 <b>Kategorie:</b> {escape_html(category)} | {platform_label}")
                else:
                    caption_lines.append(f"📡 <b>Plattform:</b> {platform_label}")

                caption_lines.append("")
                if formatted_date:
                    caption_lines.append(f"📅 <b>Datum:</b> {escape_html(formatted_date)}")
                caption_lines.append(f"⏱ <b>Gesamtdauer:</b> {escape_html(duration)}")
                caption_lines.append(f"💾 <b>Gesamtgröße:</b> {actual_size_mb} MB ({total_parts} Teile)")
                caption_lines.append(f"🆔 <b>ID:</b> <code>{escape_html(recording_id)}</code>")
                if source_line:
                    caption_lines.append(source_line)
                main_caption = "\n".join(caption_lines)
                display_filename_1 = f"{clean_streamer}_{job_id}_part01.mp4"
                upload_files.append({"path": split_parts[0], "caption": main_caption, "filename": display_filename_1})

                # Teil 2..N nummeriert
                for idx, part_path in enumerate(split_parts[1:], start=2):
                    sub_caption_lines = [
                        f"🎥 <b>{heading} (Teil {idx}/{total_parts})</b>\n",
                        f"👤 <b>{person_label}:</b> {escape_html(streamer)}",
                        f"📌 <b>Titel:</b> {escape_html(title)}"
                    ]
                    if formatted_date:
                        sub_caption_lines.append(f"📅 <b>Datum:</b> {escape_html(formatted_date)}")
                    sub_caption_lines.append(f"🆔 <b>ID:</b> <code>{escape_html(recording_id)}</code>")
                    if source_line:
                        sub_caption_lines.append(source_line)
                    sub_caption = "\n".join(sub_caption_lines)
                    display_filename_n = f"{clean_streamer}_{job_id}_part{idx:02d}.mp4"
                    upload_files.append({"path": part_path, "caption": sub_caption, "filename": display_filename_n})
            elif not upload_files:
                caption_lines = [
                    f"🎥 <b>{heading}</b>\n",
                    f"👤 <b>{person_label}:</b> {escape_html(streamer)}",
                    f"📌 <b>Titel:</b> {escape_html(title)}"
                ]
                if category:
                    caption_lines.append(f"🎮 <b>Kategorie:</b> {escape_html(category)} | {platform_label}")
                else:
                    caption_lines.append(f"📡 <b>Plattform:</b> {platform_label}")

                caption_lines.append("")
                if formatted_date:
                    caption_lines.append(f"📅 <b>Datum:</b> {escape_html(formatted_date)}")
                caption_lines.append(f"⏱ <b>Dauer:</b> {escape_html(duration)}")
                caption_lines.append(f"💾 <b>Größe:</b> {actual_size_mb} MB")
                caption_lines.append(f"🆔 <b>ID:</b> <code>{escape_html(recording_id)}</code>")
                if source_line:
                    caption_lines.append(source_line)
                caption = "\n".join(caption_lines)
                display_filename_single = f"{clean_streamer}_{job_id}.mp4"
                upload_files.append({"path": temp_video, "caption": caption, "filename": display_filename_single})

            await JOB_STORE.aupdate(key, parts=upload_files, stage="uploading")
            if saved_parts:
                logger.info(f"[{job_id}] Setze Upload mit {len(upload_files)} gespeicherten Teil(en) fort.")

            # 4. Upload zu Telegram (Parallel Chunk-Upload mit Fallback)
            uploaded_message_ids = []
            total_upload_files = len(upload_files)
            for part_idx, part in enumerate(upload_files, start=1):
                raise_if_cancelled(key)
                if part.get("message_id"):
                    uploaded_message_ids.append(part["message_id"])
                    logger.info(
                        f"[{job_id}] Teil {part_idx}/{total_upload_files} wurde bereits hochgeladen "
                        f"(Message ID: {part['message_id']}), ueberspringe."
                    )
                    continue

                file_to_upload = part["path"]
                file_caption = part["caption"]
                display_filename = part["filename"]
                file_mb = round(os.path.getsize(file_to_upload) / (1024 * 1024), 1)
                upload_mode_label = f"User-Session ({state.user_display_name})" if upload_client is state.user_client else "Bot-Client"
                logger.info(f"[{job_id}] Sende {display_filename} ({file_mb} MB) zu Chat {chat_id} via {upload_mode_label} (Parallele Worker: {PARALLEL_WORKERS})...")

                if state.active_job:
                    state.active_job['stage'] = 'uploading'
                    state.active_job['stage_label'] = f"Upload Teil {part_idx}/{total_upload_files}"
                    state.active_job['current_part'] = part_idx
                    state.active_job['total_parts'] = total_upload_files
                    state.active_job['part_name'] = display_filename
                    state.active_job['pct'] = 0

                last_reported_pct = -1
                last_calc_time = time.time()
                last_calc_bytes = 0
                last_ui_update_time = 0.0

                def make_progress_callback(f_name, p_idx, p_total):
                    nonlocal last_reported_pct, last_calc_time, last_calc_bytes, last_ui_update_time
                    def callback(current, total):
                        nonlocal last_reported_pct, last_calc_time, last_calc_bytes, last_ui_update_time
                        raise_if_cancelled(key)
                        pct = int(current / total * 100) if total else 0
                        now = time.time()
                        time_diff = now - last_calc_time
                        if time_diff >= 1.0:
                            bytes_diff = current - last_calc_bytes
                            speed_mbps = (bytes_diff / (1024 * 1024)) / time_diff if time_diff > 0 else 0.0
                            eta_sec = (total - current) / (speed_mbps * 1024 * 1024) if speed_mbps > 0 and total > current else None
                            last_calc_time = now
                            last_calc_bytes = current

                            if state.active_job:
                                state.active_job['speed_mbps'] = speed_mbps
                                state.active_job['eta_seconds'] = eta_sec

                        if now - last_ui_update_time >= 0.5 or current >= total:
                            last_ui_update_time = now
                            if state.active_job:
                                state.active_job['bytes_done'] = current
                                state.active_job['bytes_total'] = total
                                state.active_job['pct'] = pct
                                state.active_job['stage'] = 'uploading'
                                state.active_job['stage_label'] = f"Upload Teil {p_idx}/{p_total}"

                        if pct >= last_reported_pct + 25:
                            last_reported_pct = (pct // 25) * 25
                            logger.info(f"[{job_id}] Upload {f_name}: {last_reported_pct}% ({round(current/(1024*1024))} / {round(total/(1024*1024))} MB)")
                    return callback

                try:
                    # Video-Attribute (Breite, Höhe, Dauer) für natives Telegram-Streaming auslesen
                    v_meta = await get_video_metadata(file_to_upload)
                    attributes = [
                        DocumentAttributeVideo(
                            duration=int(v_meta.get("duration") or 0),
                            w=int(v_meta.get("width") or 1280),
                            h=int(v_meta.get("height") or 720),
                            supports_streaming=True
                        ),
                        DocumentAttributeFilename(file_name=display_filename)
                    ]

                    # Paralleler Upload der 512KB Chunks über mehrere MTProto-Verbindungen
                    uploaded_handle = await fast_upload_file(
                        client=upload_client,
                        file_path=file_to_upload,
                        max_workers=PARALLEL_WORKERS,
                        progress_callback=make_progress_callback(display_filename, part_idx, total_upload_files)
                    )

                    # Bereits hochgeladenen File-Handle mit Metadaten an den Chat senden
                    msg = await upload_client.send_file(
                        entity=chat_id,
                        file=uploaded_handle,
                        caption=file_caption,
                        thumb=temp_thumb if temp_thumb and os.path.exists(temp_thumb) else None,
                        attributes=attributes,
                        parse_mode='html',
                        supports_streaming=True
                    )
                except JobCancelled:
                    raise
                except Exception as upload_err:
                    logger.warning(f"[{job_id}] Paralleler Upload fehlgeschlagen ({upload_err}), starte sequentiellen Standard-Upload...", exc_info=True)
                    msg = await upload_client.send_file(
                        entity=chat_id,
                        file=file_to_upload,
                        caption=file_caption,
                        thumb=temp_thumb if temp_thumb and os.path.exists(temp_thumb) else None,
                        parse_mode='html',
                        supports_streaming=True,
                        progress_callback=make_progress_callback(display_filename, part_idx, total_upload_files)
                    )

                uploaded_message_ids.append(msg.id)
                part["message_id"] = msg.id
                await JOB_STORE.aupdate(key, parts=upload_files, uploaded_message_ids=uploaded_message_ids)
                logger.info(f"[{job_id}] Upload erfolgreich! Message ID: {msg.id}")

            # 4b. Weiterleiten in Forum-Supergruppe und Topic-Sortierung (falls konfiguriert)
            raise_if_cancelled(key)
            forum_message_ids = list(record.get("forum_message_ids") or [])
            target_topic_id = record.get("topic_id")
            if forum_chat_id and uploaded_message_ids and not forum_message_ids:
                try:
                    topic_title = data.get("topic_name") or streamer or "Allgemein"
                    if state.active_job:
                        state.active_job['stage'] = 'forwarding'
                        state.active_job['stage_label'] = f"Weiterleitung in Topic '{topic_title}'"

                    target_topic_id = await topic_manager.get_or_create_topic(
                        client=state.telegram_client,
                        forum_chat_id=forum_chat_id,
                        title=topic_title
                    )
                    forum_message_ids = await topic_manager.forward_messages_to_topic(
                        client=state.telegram_client,
                        from_chat=chat_id,
                        to_forum_chat=forum_chat_id,
                        message_ids=uploaded_message_ids,
                        topic_id=target_topic_id,
                        drop_author=FORWARD_DROP_AUTHOR
                    )
                    await JOB_STORE.aupdate(key, forum_message_ids=forum_message_ids, topic_id=target_topic_id)
                    logger.info(f"[{job_id}] Video-Nachricht(en) erfolgreich in Forum {forum_chat_id} (Topic '{topic_title}' [ID {target_topic_id}]) weitergeleitet.")
                except Exception as fwd_err:
                    logger.error(f"[{job_id}] Fehler beim Weiterleiten in Forum-Topic: {fwd_err}", exc_info=True)
                    raise
            elif forum_message_ids:
                logger.info(f"[{job_id}] Weiterleitung wurde bereits erledigt, ueberspringe.")
                if 'topic_title' not in locals():
                    topic_title = data.get("topic_name") or streamer or "Allgemein"

            # 5. Direkt auf Streamrecorder als 'downloaded' markieren (falls Cookie vorhanden)
            raw_cookie = data.get("cookie") or os.getenv("STREAMRECORDER_COOKIE")
            sr_cookie = sanitize_cookie(raw_cookie)
            if source != "rss" and sr_cookie and recording_id:
                try:
                    mark_url = f"https://streamrecorder.io/api/user/setdownloaded?fileid={recording_id}"
                    headers = {
                        "Cookie": sr_cookie,
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"
                    }
                    timeout = ClientTimeout(total=15)
                    async with ClientSession(timeout=timeout) as session:
                        async with session.get(mark_url, headers=headers) as mark_resp:
                            resp_text = await mark_resp.text()
                            logger.info(f"[{job_id}] Streamrecorder Auto-Mark: HTTP {mark_resp.status} (Antwort: {resp_text[:100]})")
                            if mark_resp.status in (401, 403) or "login" in resp_text.lower() or "unauthorized" in resp_text.lower():
                                await send_cookie_alert(
                                    f"streamrecorder:{streamer}",
                                    "Streamrecorder-Cookie abgelaufen",
                                    f"Streamer: {streamer}\nsetdownloaded HTTP {mark_resp.status}: {resp_text[:150]}",
                                )
                except Exception as e:
                    logger.warning(f"[{job_id}] Konnte Streamrecorder nicht als downloaded markieren: {e}")

            if state.active_job:
                state.history.appendleft({
                    "job_id": job_id,
                    "streamer": streamer,
                    "title": title,
                    "platform": platform,
                    "source": source,
                    "parts": len(uploaded_message_ids),
                    "total_size_mb": actual_size_mb,
                    "topic_id": target_topic_id,
                    "topic_name": topic_title if 'topic_title' in locals() else streamer,
                    "status": "success",
                    "finished_at": datetime.now().strftime("%d.%m.%Y %H:%M:%S")
                })
                state.active_job = None

            if target_topic_id and forum_message_ids:
                await JOB_STORE.aappend_vod_index({
                    "key": key,
                    "job_id": job_id,
                    "forum_chat_id": str(forum_chat_id),
                    "topic_id": int(target_topic_id),
                    "message_id": int(forum_message_ids[0]),
                    "message_ids": [int(m) for m in forum_message_ids],
                    "streamer": streamer,
                    "topic_name": topic_title if 'topic_title' in locals() else streamer,
                    "title": title,
                    "platform": platform,
                    "duration": duration,
                    "size_mb": actual_size_mb,
                    "recorded_at": recorded_at,
                })

            await JOB_STORE.acomplete(key)
            return {
                "status": "success",
                "message_id": uploaded_message_ids[0],
                "message_ids": uploaded_message_ids,
                "parts": len(uploaded_message_ids),
                "chat_id": chat_id,
                "forum_chat_id": forum_chat_id,
                "topic_id": target_topic_id,
                "forwarded_message_ids": forum_message_ids
            }, 200

    except JobCancelled as cancel_err:
        await finish_cancelled(str(cancel_err))
        return {
            "status": "cancelled",
            "job_id": job_id,
            "key": key,
            "message": "Job wurde abgebrochen."
        }, 200

    except asyncio.CancelledError:
        # Wartende Jobs werden hart gecancelt; laufende Jobs nur als Safety-Net.
        if key in state.job_cancel_requested:
            await finish_cancelled("Job wurde manuell abgebrochen.")
            return {
                "status": "cancelled",
                "job_id": job_id,
                "key": key,
                "message": "Job wurde abgebrochen."
            }, 200
        raise

    except Exception as e:
        keep_files = True
        try:
            await JOB_STORE.afail(key, str(e))
        except Exception as store_err:
            logger.warning(f"[{job_id}] Konnte Job-State nicht speichern: {store_err}")
        logger.error(f"[{job_id}] Fehler bei Verarbeitung: {e}", exc_info=True)
        if state.active_job:
            state.history.appendleft({
                "job_id": job_id,
                "streamer": streamer,
                "title": title,
                "platform": platform,
                "source": source,
                "parts": len(uploaded_message_ids),
                "total_size_mb": actual_size_mb,
                "topic_id": None,
                "topic_name": None,
                "status": "failed",
                "error": str(e),
                "finished_at": datetime.now().strftime("%d.%m.%Y %H:%M:%S")
            })
            state.active_job = None
        return {"error": str(e)}, 500

    finally:
        if in_queue:
            state.waiting_count -= 1
        if 'job_info' in locals() and job_info in state.waiting_queue:
            state.waiting_queue.remove(job_info)

        state.job_active.discard(key)
        state.job_running.discard(key)
        state.job_tasks.pop(key, None)
        timer = state.job_cancel_timers.pop(key, None)
        if timer is not None:
            timer.cancel()
        pending_event = state.job_events.pop(key, None)
        if pending_event is not None:
            pending_event.set()

        # 6. Aufräumen: nur wenn der Job abgeschlossen ist, nicht bei Fehlern/Shutdown
        try:
            if keep_files:
                logger.info(f"[{job_id}] Job-Verzeichnis bleibt fuer Wiederaufnahme erhalten: {job_dir}")
            elif os.path.exists(job_dir):
                shutil.rmtree(job_dir, ignore_errors=True)
                logger.info(f"[{job_id}] Temporäres Job-Verzeichnis gelöscht: {job_dir}")
        except Exception as e:
            logger.warning(f"[{job_id}] Konnte Job-Verzeichnis {job_dir} nicht löschen: {e}")


def is_internal_authorized(request) -> bool:
    """Prüft Bearer- oder X-API-Token, sofern INTERNAL_API_TOKEN gesetzt ist."""
    if not INTERNAL_API_TOKEN:
        return True
    auth_header = request.headers.get("Authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = request.headers.get("X-API-Token", "").strip()
    if not token:
        return False
    return hmac.compare_digest(token, INTERNAL_API_TOKEN)


def check_rss_auth(request):
    """Dashboard-Prefix verlangt Session-Auth, interne /rss/*-Routen API-Token."""
    if request.path.startswith("/voduploader/"):
        if not get_authed_session(request):
            return web.json_response({"error": "Unauthorized"}, status=401)
        return None
    if not is_internal_authorized(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    return None


async def handle_upload(request):
    if not is_internal_authorized(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)

    key = JOB_STORE.key_for(data)
    if key in state.job_running:
        logger.info(f"[{key}] Doppelter Upload-Request ignoriert (Job laeuft bereits).")
        return web.json_response({"status": "duplicate", "reason": "running", "key": key}, status=202)
    if JOB_STORE.is_done(key):
        logger.info(f"[{key}] Doppelter Upload-Request ignoriert (Job bereits abgeschlossen).")
        return web.json_response({"status": "duplicate", "reason": "already_done", "key": key}, status=202)

    payload, status = await process_job(data)
    return web.json_response(payload, status=status)


async def archive_rss_item(item: RssItem) -> dict:
    """Baut aus einem Feed-Item einen Job fuer die bestehende Upload-Pipeline."""
    duration = format_duration_seconds(item.duration) if item.duration else "N/A"
    job_data = {
        "download_url": item.url,
        "download_backend": "notube",
        "source": "rss",
        "source_url": item.url,
        "recording_id": item.recording_id,
        "streamer": item.channel,
        "title": item.title,
        "thumbnail_url": item.thumbnail,
        "platform": item.platform,
        "recorded_at": item.published_iso,
        "duration": duration,
        "chat_id": RSS_ARCHIVE_CHAT_ID or DEFAULT_CHAT_ID,
        "forum_chat_id": RSS_ARCHIVE_FORUM_CHAT_ID or DEFAULT_FORUM_CHAT_ID,
        "topic_name": item.channel if RSS_TOPIC_PER_FEED else None,
    }
    payload, status = await asyncio.create_task(process_job(job_data))

    if status == 202 and payload.get("status") == "duplicate":
        key = payload.get("key") or JOB_STORE.key_for(job_data)
        event = state.job_events.get(key)
        if event is not None:
            logger.info(f"[{key}] Job laeuft bereits, warte auf Abschluss (Wiederaufnahme).")
            await event.wait()
        if key in state.cancelled_jobs:
            return {"status": "cancelled", "key": key}
        record = JOB_STORE.get(key)
        if record is not None and record.get("status") == "failed":
            raise RuntimeError(record.get("error") or "Job fehlgeschlagen")
        return {"status": "duplicate", "key": key}

    if status >= 400:
        raise RuntimeError(payload.get("error") or f"HTTP {status}")
    return payload


rss_archiver = RssArchiver(
    on_item=archive_rss_item,
    state_file=RSS_STATE_FILE,
    opml_file=RSS_OPML_FILE or None,
    feed_urls=RSS_FEED_URLS,
    feed_titles=RSS_FEED_TITLES,
    interval=RSS_POLL_INTERVAL,
    initial_backfill=RSS_INITIAL_BACKFILL,
    max_item_age_hours=RSS_MAX_ITEM_AGE_HOURS,
    max_items_per_poll=RSS_MAX_ITEMS_PER_POLL,
    max_retries=RSS_MAX_RETRIES,
    retry_base_seconds=RSS_RETRY_BASE_SECONDS,
    retry_max_delay_seconds=RSS_RETRY_MAX_DELAY_SECONDS,
    live_recheck_seconds=RSS_LIVE_RECHECK_SECONDS,
    retention_days=RSS_RETENTION_DAYS,
    allow_live=RSS_ALLOW_LIVE,
    notube_cookies_file=NOTUBE_COOKIES_FILE,
    notube_cookie=NOTUBE_COOKIE,
    notube_format=NOTUBE_FORMAT,
    notube_lang=NOTUBE_LANG,
    notube_servers=NOTUBE_SERVERS,
    notube_request_timeout=NOTUBE_REQUEST_TIMEOUT,
    notube_inactivity_timeout=NOTUBE_INACTIVITY_TIMEOUT,
    notube_proxy=NOTUBE_PROXY,
    notube_captcha_provider=NOTUBE_CAPTCHA_PROVIDER,
    notube_captcha_api_key=NOTUBE_CAPTCHA_API_KEY,
    enabled=RSS_ENABLED,
    bot_pause_seconds=RSS_BOT_PAUSE_SECONDS,
    live_max_age_days=RSS_LIVE_MAX_AGE_DAYS,
    retry_max_age_days=RSS_RETRY_MAX_AGE_DAYS,
    max_retries_per_poll=RSS_MAX_RETRIES_PER_POLL,
    on_cookie_alert=send_cookie_alert,
)


async def handle_cookie_alert(request):
    if not is_internal_authorized(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    try:
        data = await request.json()
    except Exception:
        return web.json_response({"error": "Invalid JSON"}, status=400)
    alert_key = str(data.get("key") or "manual").strip()
    title = str(data.get("title") or "Cookie-Warnung").strip()
    details = str(data.get("details") or "").strip()
    sent = await send_cookie_alert(alert_key, title, details)
    return web.json_response({"status": "ok", "sent": sent})


STREAMRECORDER_COOKIE_FILES = {
    "ripperchieff": "streamrecorder.io ripperchieff.txt",
    "karpfenchieff": "streamrecorder karpfenchieff.txt",
    "karbfenchieff": "streamrecorder.io_ karbfenchieff.txt",
}


def _read_netscape_cookie_header(file_path: str) -> str:
    pairs = []
    with open(file_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5].strip():
                pairs.append(f"{parts[5].strip()}={parts[6]}")
    return "; ".join(pairs)


async def handle_streamrecorder_cookie(request):
    if not is_internal_authorized(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    account = (request.query.get("account") or "").strip().lower()
    if account not in STREAMRECORDER_COOKIE_FILES:
        return web.json_response(
            {"error": f"Unknown account '{account}'. Valid: {list(STREAMRECORDER_COOKIE_FILES)}"},
            status=400,
        )
    try:
        limit = max(1, min(100, int(request.query.get("limit", "10"))))
    except ValueError:
        limit = 10

    ytdlp_dir = os.path.dirname(NOTUBE_COOKIES_FILE) or "/app/ytdlp"
    filename = STREAMRECORDER_COOKIE_FILES[account]
    cookie_path = os.path.join(ytdlp_dir, filename)
    if not os.path.exists(cookie_path):
        return web.json_response({"error": f"Cookie file not found: {filename}"}, status=404)

    cookie_str = _read_netscape_cookie_header(cookie_path)
    if not cookie_str:
        return web.json_response({"error": f"No cookies parsed from {filename}"}, status=422)

    return web.json_response(
        {
            "account": account,
            "cookie": cookie_str,
            "limit": limit,
            "file": filename,
        }
    )


async def handle_rss_status(request):
    auth_err = check_rss_auth(request)
    if auth_err is not None:
        return auth_err
    return web.json_response(rss_archiver.status())


async def handle_rss_check(request):
    auth_err = check_rss_auth(request)
    if auth_err is not None:
        return auth_err
    if not RSS_ENABLED:
        return web.json_response({"status": "disabled"}, status=503)
    started = rss_archiver.trigger()
    return web.json_response(
        {"status": "started" if started else "busy"},
        status=202 if started else 409,
    )


async def handle_rss_backfill(request):
    auth_err = check_rss_auth(request)
    if auth_err is not None:
        return auth_err
    if not RSS_ENABLED:
        return web.json_response({"status": "disabled"}, status=503)
    try:
        limit = int(request.query.get("limit", "10"))
    except (TypeError, ValueError):
        limit = 10
    limit = max(1, min(limit, 50))
    started = rss_archiver.trigger_backfill(limit)
    return web.json_response(
        {"status": "started" if started else "busy", "limit": limit},
        status=202 if started else 409,
    )


async def handle_rss_retry_reset(request):
    """Setzt den Retry-Backoff zurueck (z. B. nach einem Cookie-Wechsel)."""
    if not get_authed_session(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    if not RSS_ENABLED:
        return web.json_response({"status": "disabled"}, status=503)
    reset = rss_archiver.reset_retries()
    started = rss_archiver.trigger()
    return web.json_response({
        "status": "ok",
        "reset": reset,
        "poll_started": started,
    })


async def handle_n8n_run(request):
    """Startet einen (oder alle) n8n-Workflow(s) ueber deren Webhook-Trigger."""
    if not get_authed_session(request):
        return web.json_response({"error": "Unauthorized"}, status=401)
    if not N8N_WEBHOOKS:
        return web.json_response({"status": "disabled"}, status=503)

    name = (request.query.get("name") or "").strip()
    if name and name not in N8N_WEBHOOKS:
        return web.json_response(
            {"error": "Unknown workflow", "available": sorted(N8N_WEBHOOKS)},
            status=404,
        )

    targets = [name] if name else list(N8N_WEBHOOKS)
    now = time.time()
    results = []
    timeout = ClientTimeout(total=N8N_WEBHOOK_TIMEOUT)

    async with ClientSession(timeout=timeout) as session:
        for target in targets:
            last = state.n8n_last_trigger.get(target, 0.0)
            if N8N_TRIGGER_COOLDOWN and (now - last) < N8N_TRIGGER_COOLDOWN:
                results.append({"name": target, "ok": False, "status": "cooldown"})
                continue
            state.n8n_last_trigger[target] = now
            try:
                async with session.post(N8N_WEBHOOKS[target]) as resp:
                    body = await resp.text()
                    ok = resp.status < 400
                    logger.info(f"n8n-Workflow '{target}' gestartet (HTTP {resp.status})")
                    results.append({
                        "name": target,
                        "ok": ok,
                        "http_status": resp.status,
                        "response": body[:200],
                    })
            except asyncio.TimeoutError:
                logger.warning(f"n8n-Workflow '{target}': Timeout nach {N8N_WEBHOOK_TIMEOUT}s")
                results.append({"name": target, "ok": False, "status": "timeout"})
            except Exception as exc:
                logger.warning(f"n8n-Workflow '{target}' fehlgeschlagen: {exc}")
                results.append({"name": target, "ok": False, "status": "error"})

    started = [r for r in results if r["ok"]]
    if not started:
        status = 429 if all(r.get("status") == "cooldown" for r in results) else 502
        return web.json_response({"status": "failed", "workflows": results}, status=status)

    return web.json_response(
        {"status": "started", "workflows": results},
        status=202,
    )


async def handle_job_cancel(request):
    """Bricht einen wartenden oder laufenden Job ab (Dashboard-Session noetig)."""
    if not get_authed_session(request):
        return web.json_response({"error": "Unauthorized"}, status=401)

    try:
        data = await request.json()
    except Exception:
        data = {}

    key = resolve_job_key(
        str(data.get("key") or "").strip() or None,
        str(data.get("job_id") or "").strip() or None,
    )
    if not key:
        return web.json_response(
            {"error": "Job nicht gefunden", "status": "not_found"},
            status=404,
        )

    result = request_job_cancel(key)
    if result == "not_found":
        return web.json_response(
            {"error": "Job nicht gefunden", "status": "not_found", "key": key},
            status=404,
        )

    return web.json_response({"status": result, "key": key}, status=202)


async def handle_health(request):
    is_busy = state.upload_lock.locked()
    split_threshold_bytes, target_part_bytes = get_split_limits()
    return web.json_response({
        "status": "ok",
        "bot": "Ripperbot",
        "busy": is_busy,
        "queue_length": state.waiting_count,
        "upload_mode": "user_premium" if state.user_upload_enabled else "bot",
        "user_session_active": state.user_upload_enabled,
        "user_is_premium": state.user_is_premium,
        "split_threshold_mb": round(split_threshold_bytes / (1024 * 1024)),
        "target_part_size_mb": round(target_part_bytes / (1024 * 1024)),
        "parallel_workers": PARALLEL_WORKERS,
        "chat_id": DEFAULT_CHAT_ID,
        "forum_chat_id": DEFAULT_FORUM_CHAT_ID,
        "forward_drop_author": FORWARD_DROP_AUTHOR,
        "rss": rss_archiver.summary()
    })

# --- Dashboard & Telegram Authentication Handlers ---

def get_authed_session(request):
    """Gibt die aktive Dashboard-Session zurück oder None."""
    session_id = request.cookies.get("vod_session")
    if not session_id:
        return None
    session = state.active_sessions.get(session_id)
    if not session:
        return None
    now = time.time()
    try:
        expires_at = float(session.get("expires_at", 0))
    except (TypeError, ValueError):
        expires_at = 0.0
    created_raw = session.get("created_at")
    expired = now >= expires_at
    if not expired and created_raw is not None:
        try:
            expired = (now - float(created_raw)) >= DASHBOARD_SESSION_TTL_SECONDS
        except (TypeError, ValueError):
            expired = True
    if expired:
        state.active_sessions.pop(session_id, None)
        state.save_sessions()
        return None
    return session


def count_mapped_topics() -> int:
    """Anzahl eindeutiger Topic-IDs über alle Chats im Cache."""
    topic_ids = set()
    for chat_topics in topic_manager.cache.values():
        if isinstance(chat_topics, dict):
            topic_ids.update(
                tid for tid in chat_topics.values()
                if isinstance(tid, int) and not isinstance(tid, bool)
            )
    return len(topic_ids)


# --- Topic-Verwaltung ---

def _json_error(message: str, status: int = 400):
    return web.json_response({"error": message}, status=status)


def topic_chat_ids() -> list[str]:
    chats = [
        str(key) for key, value in topic_manager.cache.items()
        if isinstance(value, dict)
    ]
    configured = str(DEFAULT_FORUM_CHAT_ID).strip() if DEFAULT_FORUM_CHAT_ID else ""
    if configured and configured not in chats:
        chats.insert(0, configured)
    return chats


def resolve_topic_chat(raw=None) -> str:
    configured = str(DEFAULT_FORUM_CHAT_ID).strip() if DEFAULT_FORUM_CHAT_ID else ""
    candidate = str(raw).strip() if raw not in (None, "") else ""
    chats = topic_chat_ids()
    if candidate:
        if candidate in chats or candidate == configured:
            return candidate
        raise ValueError("Unbekannter Chat.")
    if configured:
        return configured
    if chats:
        return chats[0]
    raise ValueError("Kein Forum-Chat konfiguriert.")


def validate_topic_name(value) -> str:
    name = str(value or "").strip()
    if not name:
        raise ValueError("Name darf nicht leer sein.")
    if len(name) > 128:
        raise ValueError("Name ist zu lang (max. 128 Zeichen).")
    return name


def find_alias(chat_id: str, name: str) -> str | None:
    """Sucht einen Alias case-insensitiv (wie das Smart-Matching des Bots)."""
    target = str(name or "").strip().casefold()
    for alias in topic_manager.list_topics(chat_id):
        if alias.strip().casefold() == target:
            return alias
    return None


def parse_topic_id(value) -> int:
    if isinstance(value, bool):
        raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
    if isinstance(value, int):
        topic_id = value
    else:
        text = str(value or "").strip()
        if not text.isdigit():
            raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
        topic_id = int(text)
    if topic_id <= 0:
        raise ValueError("Topic-ID muss eine positive Ganzzahl sein.")
    return topic_id


def choose_topic_display_name(aliases: list[str]) -> str:
    """Wählt einen möglichst lesbaren Alias als Anzeigenamen der Gruppe."""
    def score(alias: str) -> int:
        points = 0
        if not alias.startswith('@'):
            points += 2
        if not alias.startswith('_'):
            points += 1
        if not alias.isdigit():
            points += 2
        if ' ' in alias:
            points += 1
        if any(ch.isupper() for ch in alias):
            points += 1
        if '.' in alias:
            points -= 1
        return points

    return sorted(aliases, key=lambda a: (-score(a), len(a), a.lower()))[0]


def build_topics_payload(chat_id: str) -> dict:
    groups: dict[int, list[str]] = {}
    for alias, topic_id in topic_manager.list_topics(chat_id).items():
        groups.setdefault(topic_id, []).append(alias)

    topics = []
    for topic_id, aliases in groups.items():
        aliases = sorted(aliases, key=lambda a: a.lower())
        if TELEGRAM_CHANNEL_USERNAME:
            topic_link = f"https://t.me/{TELEGRAM_CHANNEL_USERNAME}/{topic_id}"
        else:
            chat_num = chat_id[4:] if chat_id.startswith("-100") else chat_id.lstrip("-")
            topic_link = f"https://t.me/c/{chat_num}/{topic_id}"
        topics.append({
            "topic_id": topic_id,
            "name": choose_topic_display_name(aliases),
            "aliases": aliases,
            "link": topic_link,
        })
    topics.sort(key=lambda row: row["name"].lower())

    return {
        "chat_id": chat_id,
        "chats": topic_chat_ids(),
        "forum_chat_id": str(DEFAULT_FORUM_CHAT_ID).strip() if DEFAULT_FORUM_CHAT_ID else "",
        "topics": topics,
        "alias_count": sum(len(row["aliases"]) for row in topics),
    }


async def handle_topics_page(request):
    if not get_authed_session(request):
        raise web.HTTPFound('/voduploader')
    return web.Response(text=TOPICS_HTML, content_type='text/html')


async def handle_topics_list(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        chat_id = resolve_topic_chat(request.query.get('chat_id'))
    except ValueError as exc:
        return _json_error(str(exc))
    return web.json_response(build_topics_payload(chat_id))


async def handle_topic_create(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        data = await request.json()
    except Exception:
        return _json_error("Ungültige Anfrage.")
    if not isinstance(data, dict):
        return _json_error("JSON-Objekt erwartet.")

    try:
        chat_id = resolve_topic_chat(data.get('chat_id'))
        name = validate_topic_name(data.get('name'))
        create_raw = data.get('create')
        create_in_telegram = (
            create_raw is True or str(create_raw).strip().lower() in ('true', '1', 'yes')
        )

        existing_alias = find_alias(chat_id, name)
        existing_topic_id = (
            topic_manager.list_topics(chat_id).get(existing_alias)
            if existing_alias is not None else None
        )

        if create_in_telegram:
            if existing_alias is not None:
                return _json_error(
                    f"Der Name '{existing_alias}' existiert bereits "
                    f"(Topic {existing_topic_id}). Bitte einen anderen Namen wählen.",
                    409,
                )
            if not state.telegram_client:
                return _json_error("Telegram-Client ist noch nicht verbunden.", 503)
            topic_id = await topic_manager.create_topic(
                state.telegram_client, chat_id, name
            )
        else:
            topic_id = parse_topic_id(data.get('topic_id'))
            if existing_alias is not None and existing_topic_id != topic_id:
                return _json_error(
                    f"Der Name '{existing_alias}' ist bereits dem Topic "
                    f"{existing_topic_id} zugeordnet.",
                    409,
                )
            topic_manager.add_alias(chat_id, name, topic_id)
    except ValueError as exc:
        return _json_error(str(exc))
    except Exception as exc:
        logger.error(f"Topic konnte nicht erstellt werden: {exc}", exc_info=True)
        return _json_error(f"Topic konnte nicht erstellt werden: {exc}", 502)

    logger.info(f"Topic-Verwaltung: '{name}' -> Topic {topic_id} hinzugefügt.")
    return web.json_response({"status": "ok", "topic_id": topic_id})


async def handle_topic_update(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        data = await request.json()
    except Exception:
        return _json_error("Ungültige Anfrage.")
    if not isinstance(data, dict):
        return _json_error("JSON-Objekt erwartet.")

    try:
        chat_id = resolve_topic_chat(data.get('chat_id'))
        old_topic_id = parse_topic_id(data.get('topic_id'))
        new_topic_id = parse_topic_id(data.get('new_topic_id'))
    except ValueError as exc:
        return _json_error(str(exc))

    existing_ids = set(topic_manager.list_topics(chat_id).values())
    if old_topic_id not in existing_ids:
        return _json_error("Topic nicht gefunden.", 404)
    if new_topic_id != old_topic_id and new_topic_id in existing_ids:
        return _json_error(
            f"Topic-ID {new_topic_id} existiert bereits. Bitte zuerst die andere Gruppe löschen.",
            409,
        )

    changed = topic_manager.remap_topic(chat_id, old_topic_id, new_topic_id)
    logger.info(
        f"Topic-Verwaltung: Topic {old_topic_id} -> {new_topic_id} "
        f"({changed} Alias(e) aktualisiert)."
    )
    return web.json_response({"status": "ok", "changed": changed})


async def handle_topic_delete(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        chat_id = resolve_topic_chat(request.query.get('chat_id'))
        topic_id = parse_topic_id(request.query.get('topic_id'))
    except ValueError as exc:
        return _json_error(str(exc))

    removed = topic_manager.delete_topic(chat_id, topic_id)
    if not removed:
        return _json_error("Topic nicht gefunden.", 404)
    logger.info(f"Topic-Verwaltung: Topic {topic_id} mit {removed} Alias(en) gelöscht.")
    return web.json_response({"status": "ok", "removed": removed})


async def handle_topic_alias_create(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        data = await request.json()
    except Exception:
        return _json_error("Ungültige Anfrage.")
    if not isinstance(data, dict):
        return _json_error("JSON-Objekt erwartet.")

    try:
        chat_id = resolve_topic_chat(data.get('chat_id'))
        name = validate_topic_name(data.get('name'))
        topic_id = parse_topic_id(data.get('topic_id'))
    except ValueError as exc:
        return _json_error(str(exc))

    existing_alias = find_alias(chat_id, name)
    existing = (
        topic_manager.list_topics(chat_id).get(existing_alias)
        if existing_alias is not None else None
    )
    if existing is not None and existing != topic_id:
        return _json_error(
            f"Der Name '{existing_alias}' ist bereits dem Topic {existing} zugeordnet.",
            409,
        )
    topic_manager.add_alias(chat_id, name, topic_id)
    logger.info(f"Topic-Verwaltung: Alias '{name}' -> Topic {topic_id} hinzugefügt.")
    return web.json_response({"status": "ok"})


async def handle_topic_alias_delete(request):
    if not get_authed_session(request):
        return _json_error("Unauthorized", 401)
    try:
        chat_id = resolve_topic_chat(request.query.get('chat_id'))
        name = validate_topic_name(request.query.get('name'))
    except ValueError as exc:
        return _json_error(str(exc))

    if not topic_manager.remove_alias(chat_id, name):
        return _json_error("Alias nicht gefunden.", 404)
    logger.info(f"Topic-Verwaltung: Alias '{name}' entfernt.")
    return web.json_response({"status": "ok"})


async def handle_dashboard_page(request):
    if get_authed_session(request):
        return web.Response(text=DASHBOARD_HTML, content_type='text/html')
    return web.Response(text=LOGIN_HTML, content_type='text/html')

async def handle_auth_request(request):
    token = secrets.token_hex(12)
    state.pending_auth[token] = {
        "status": "pending",
        "created_at": time.time(),
        "user": ""
    }
    # Aufräumen von Tokens älter als 10 Minuten
    now = time.time()
    for t in list(state.pending_auth.keys()):
        if now - state.pending_auth[t].get("created_at", 0) > 600:
            del state.pending_auth[t]

    deep_link = f"https://t.me/{state.bot_username}?start=login_{token}" if state.bot_username else f"https://t.me/?start=login_{token}"
    return web.json_response({
        "token": token,
        "bot_username": state.bot_username,
        "deep_link": deep_link
    })

async def handle_auth_check(request):
    token = request.query.get("token")
    if not token or token not in state.pending_auth:
        return web.json_response({"status": "expired"})

    info = state.pending_auth[token]
    status = info.get("status", "pending")
    if status == "approved":
        session_id = secrets.token_urlsafe(32)
        user_name = info.get("user", "Admin")
        now = time.time()
        state.active_sessions[session_id] = {
            "user": user_name,
            "created_at": now,
            "expires_at": now + DASHBOARD_SESSION_TTL_SECONDS,
        }
        del state.pending_auth[token]
        await state.asave_sessions()
        resp = web.json_response({"status": "approved", "user": user_name})
        resp.set_cookie("vod_session", session_id, max_age=DASHBOARD_SESSION_TTL_SECONDS, path="/", secure=True, httponly=True, samesite="Lax")
        return resp

    return web.json_response({"status": status})

async def handle_logout(request):
    session_id = request.cookies.get("vod_session")
    if session_id and session_id in state.active_sessions:
        del state.active_sessions[session_id]
        await state.asave_sessions()
    resp = web.json_response({"status": "ok"})
    resp.del_cookie("vod_session", path="/")
    return resp

async def handle_dashboard_status(request):
    session = get_authed_session(request)
    if not session:
        return web.json_response({"error": "Unauthorized"}, status=401)

    topic_count = count_mapped_topics()
    return web.json_response({
        "user": session.get("user", "Admin"),
        "queue_count": len(state.waiting_queue),
        "topic_count": topic_count,
        "active_job": state.active_job,
        "queue": list(state.waiting_queue),
        "history": list(state.history),
        "logs": list(state.log_buffer),
        "rss": rss_archiver.status(),
        "n8n_workflows": sorted(N8N_WEBHOOKS)
    })

async def handle_dashboard_events(request):
    session = get_authed_session(request)
    if not session:
        return web.Response(status=401, text="Unauthorized")

    response = web.StreamResponse(
        status=200,
        reason='OK',
        headers={
            'Content-Type': 'text/event-stream',
            'Cache-Control': 'no-cache',
            'Connection': 'keep-alive',
            'X-Accel-Buffering': 'no'
        }
    )
    await response.prepare(request)

    try:
        topic_count = count_mapped_topics()
        init_data = {
            "user": session.get("user", "Admin"),
            "queue_count": len(state.waiting_queue),
            "topic_count": topic_count,
            "active_job": state.active_job,
            "queue": list(state.waiting_queue),
            "history": list(state.history),
            "logs": list(state.log_buffer),
            "rss": rss_archiver.status(),
            "n8n_workflows": sorted(N8N_WEBHOOKS)
        }
        await response.write(f"data: {json.dumps(init_data, ensure_ascii=False)}\n\n".encode('utf-8'))

        while True:
            await asyncio.sleep(1.5)
            topic_count = count_mapped_topics()
            data = {
                "user": session.get("user", "Admin"),
                "queue_count": len(state.waiting_queue),
                "topic_count": topic_count,
                "active_job": state.active_job,
                "queue": list(state.waiting_queue),
                "history": list(state.history),
                "logs": list(state.log_buffer),
                "rss": rss_archiver.status(),
                "n8n_workflows": sorted(N8N_WEBHOOKS)
            }
            await response.write(f"data: {json.dumps(data, ensure_ascii=False)}\n\n".encode('utf-8'))
    except (asyncio.CancelledError, ConnectionResetError):
        pass

    return response

async def resume_pending_jobs():
    """Setzt nach einem Neustart angenommene, aber nicht abgeschlossene Jobs fort."""
    await asyncio.sleep(3)
    records = JOB_STORE.pending()
    if not records:
        return
    logger.info(f"Setze {len(records)} gespeicherte(n) Job(s) nach Neustart fort.")
    for record in records:
        if state.shutting_down:
            break
        payload = record.get("payload") or {}
        key = record.get("key")
        if key in state.cancelled_jobs:
            logger.info(f"[{key}] Ueberspringe abgebrochenen Job bei der Wiederaufnahme.")
            continue
        try:
            # Eigener Task, damit ein Abbruch nicht den Resume-Lauf beendet.
            await asyncio.create_task(process_job(payload, job_key=key))
        except Exception as exc:
            logger.error(f"[{key}] Wiederaufnahme fehlgeschlagen: {exc}", exc_info=True)


async def on_startup(app):
    state.configure_persistence(STATE_DIR)
    session_dir = os.path.dirname(BOT_SESSION_FILE)
    if session_dir:
        os.makedirs(session_dir, exist_ok=True)
    state.telegram_client = TelegramClient(BOT_SESSION_FILE, API_ID, API_HASH)
    await state.telegram_client.start(bot_token=BOT_TOKEN)
    me = await state.telegram_client.get_me()
    state.bot_username = getattr(me, 'username', '') or ''
    logger.info(f"Telegram Bot @{state.bot_username} Client und Queue-Lock erfolgreich gestartet!")

    if USER_SESSION_STRING or USER_SESSION_FILE:
        try:
            session_obj = StringSession(USER_SESSION_STRING) if USER_SESSION_STRING else USER_SESSION_FILE
            user_client = TelegramClient(session_obj, API_ID, API_HASH)
            await user_client.connect()
            if not await user_client.is_user_authorized():
                logger.warning(
                    "Telegram User-Session ist nicht autorisiert oder abgelaufen. "
                    "Fallback auf Bot-Upload (1.8 GiB Limit)."
                )
                await user_client.disconnect()
            else:
                u_me = await user_client.get_me()
                is_premium = bool(getattr(u_me, 'premium', False))
                u_name = f"@{u_me.username}" if getattr(u_me, 'username', None) else f"ID {u_me.id}"
                state.user_client = user_client
                state.user_is_premium = is_premium
                state.user_display_name = u_name
                if is_premium:
                    state.user_upload_enabled = True
                    thr_gb = round(get_split_limits()[0] / (1024 * 1024 * 1024), 2)
                    logger.info(
                        f"Telegram User-Session {u_name} (Premium) aktiviert: "
                        f"4-GB-Uploads aktiv (Split-Schwelle: {thr_gb} GiB)."
                    )
                    for check_cid in {c for c in (DEFAULT_CHAT_ID, RSS_ARCHIVE_CHAT_ID) if c}:
                        try:
                            ref = int(check_cid) if str(check_cid).lstrip('-').isdigit() else check_cid
                            await user_client.get_input_entity(ref)
                        except Exception as chat_err:
                            logger.warning(
                                f"User-Session {u_name} konnte Ziel-Chat {check_cid} beim Start nicht auflösen "
                                f"(Mitgliedschaft/Admin-Rechte prüfen): {chat_err}"
                            )
                else:
                    state.user_upload_enabled = False
                    logger.warning(
                        f"Telegram User-Session {u_name} hat KEIN Telegram Premium. "
                        "Fallback auf Bot-Upload (1.8 GiB Limit)."
                    )
        except Exception as user_err:
            state.user_upload_enabled = False
            logger.error(
                f"Fehler beim Starten der Telegram User-Session (Fallback auf Bot-Upload): {user_err}",
                exc_info=True,
            )

    if RSS_ENABLED:
        rss_archiver.start()
        logger.info(
            "RSS-Archiv aktiviert (OPML: %s, Feed-URLs: %d, Feed-Filter: %s, Intervall: %ss, "
            "Retries: %s, Retry-Backoff: %ss-%ss, Live-Recheck: %ss, Download: notube.cc "
            "(Format: %s), Cookies: %s).",
            RSS_OPML_FILE or "-",
            len(RSS_FEED_URLS),
            ", ".join(RSS_FEED_TITLES) if RSS_FEED_TITLES else "alle Feeds",
            RSS_POLL_INTERVAL,
            "unbegrenzt" if RSS_MAX_RETRIES <= 0 else RSS_MAX_RETRIES,
            RSS_RETRY_BASE_SECONDS,
            RSS_RETRY_MAX_DELAY_SECONDS,
            RSS_LIVE_RECHECK_SECONDS,
            NOTUBE_FORMAT,
            NOTUBE_COOKIES_FILE or "-",
        )
    else:
        logger.info("RSS-Archiv ist deaktiviert (RSS_ENABLED=false).")

    # Gespeicherte Jobs aus einem vorherigen Lauf wieder aufnehmen
    asyncio.create_task(resume_pending_jobs())

    # Registriere Telegram Bot Chat Event-Handler für Option B Dashboard Auth
    @state.telegram_client.on(events.NewMessage(pattern=r'^/start(?:\s+login_([a-zA-Z0-9_-]+))?'))
    async def handle_tg_start(event):
        if not event.is_private:
            return
        token = event.pattern_match.group(1) if event.pattern_match else None
        sender = await event.get_sender()
        username = getattr(sender, 'username', None)
        first_name = getattr(sender, 'first_name', '') or ''
        user_handle = f"@{username}".lower() if username else ""
        user_id_str = str(sender.id)

        allowed_list = [u.strip().lower() for u in ALLOWED_DASHBOARD_USERS.split(',') if u.strip()]
        is_allowed = any(
            u == user_handle or u == (username or '').lower() or u == user_id_str
            for u in allowed_list
        )

        if not is_allowed:
            logger.warning(f"Unbefugter Dashboard Login-Versuch von @{username} (ID {sender.id})")
            await event.respond("⛔ **Zugriff verweigert:** Dein Telegram-Account ist nicht für das VOD-Dashboard freigeschaltet.")
            if token and token in state.pending_auth:
                state.pending_auth[token]["status"] = "denied"
            return

        if not token or token not in state.pending_auth:
            await event.respond(
                f"👋 Hallo {first_name}!\n\n"
                f"Ich bin dein VOD-Uploader Bot. Rufe `{DASHBOARD_PUBLIC_URL}` im Browser auf, um dich am Dashboard anzumelden."
            )
            return

        state.pending_auth[token]["user"] = f"@{username}" if username else (first_name or user_id_str)
        buttons = [
            [
                Button.inline("✅ Anmelden freigeben", data=f"auth_ok:{token}".encode('utf-8')),
                Button.inline("❌ Ablehnen", data=f"auth_no:{token}".encode('utf-8'))
            ]
        ]
        await event.respond(
            f"🔐 **Login-Anfrage für VOD Dashboard**\n\n"
            f"👤 Account: `@{username or sender.id}`\n"
            f"🌐 URL: `{DASHBOARD_PUBLIC_URL}`\n"
            f"⏱ Gültig für 5 Minuten.\n\n"
            f"Möchtest du diese Anmeldung jetzt freigeben?",
            buttons=buttons
        )

    @state.telegram_client.on(events.CallbackQuery(pattern=rb'^auth_(ok|no):(.+)'))
    async def handle_tg_auth_callback(event):
        action = event.pattern_match.group(1).decode('utf-8')
        token = event.pattern_match.group(2).decode('utf-8')
        sender = await event.get_sender()
        username = getattr(sender, 'username', None)
        user_handle = f"@{username}".lower() if username else ""
        user_id_str = str(sender.id)

        allowed_list = [u.strip().lower() for u in ALLOWED_DASHBOARD_USERS.split(',') if u.strip()]
        is_allowed = any(
            u == user_handle or u == (username or '').lower() or u == user_id_str
            for u in allowed_list
        )
        if not is_allowed:
            await event.answer("⛔ Zugriff verweigert!", alert=True)
            return

        if token not in state.pending_auth:
            await event.edit("⚠️ Diese Login-Anfrage ist abgelaufen oder ungültig.")
            await event.answer("Abgelaufen")
            return

        if action == "ok":
            state.pending_auth[token]["status"] = "approved"
            await event.edit("✅ **Anmeldung erfolgreich freigegeben!**\nDu bist jetzt im Dashboard angemeldet. Du kannst zum Browser zurückkehren.")
            await event.answer("Erfolgreich freigegeben! 🎉")
        else:
            state.pending_auth[token]["status"] = "denied"
            await event.edit("❌ **Anmeldung wurde abgelehnt.**")
            await event.answer("Abgelehnt")

async def on_cleanup(app):
    state.shutting_down = True
    rss_archiver.stop()
    if state.user_client:
        await state.user_client.disconnect()
        logger.info("Telegram User-Upload-Client getrennt.")
    if state.telegram_client:
        await state.telegram_client.disconnect()
        logger.info("Telegram Bot Client getrennt.")

def create_app():
    app = web.Application()
    app.router.add_post('/upload', handle_upload)
    app.router.add_get('/health', handle_health)
    app.router.add_post('/alerts/cookie', handle_cookie_alert)
    app.router.add_get('/cookies/streamrecorder', handle_streamrecorder_cookie)
    app.router.add_post('/rss/check', handle_rss_check)
    app.router.add_get('/rss/status', handle_rss_status)
    app.router.add_post('/rss/backfill', handle_rss_backfill)
    app.router.add_post('/rss/retry', handle_rss_retry_reset)
    # Alias unter dem Traefik-Prefix, damit das Dashboard den Endpunkt erreicht.
    app.router.add_post('/voduploader/rss/check', handle_rss_check)
    app.router.add_get('/voduploader/rss/status', handle_rss_status)
    app.router.add_post('/voduploader/rss/backfill', handle_rss_backfill)
    app.router.add_post('/voduploader/api/rss/retry', handle_rss_retry_reset)

    # n8n-Workflow-Trigger (Dashboard-Buttons)
    app.router.add_post('/n8n/run', handle_n8n_run)
    app.router.add_post('/voduploader/n8n/run', handle_n8n_run)

    # Dashboard & Auth Endpunkte
    app.router.add_get('/voduploader', handle_dashboard_page)
    app.router.add_get('/voduploader/', handle_dashboard_page)
    app.router.add_post('/voduploader/api/auth/request', handle_auth_request)
    app.router.add_get('/voduploader/api/auth/check', handle_auth_check)
    app.router.add_post('/voduploader/api/logout', handle_logout)
    app.router.add_get('/voduploader/api/status', handle_dashboard_status)
    app.router.add_get('/voduploader/api/events', handle_dashboard_events)
    app.router.add_post('/voduploader/api/jobs/cancel', handle_job_cancel)
    app.router.add_static('/voduploader/static/', path=str(STATIC_DIR))

    # Topic-Verwaltung
    app.router.add_get('/voduploader/topics', handle_topics_page)
    app.router.add_get('/voduploader/topics/', handle_topics_page)
    app.router.add_get('/voduploader/api/topics', handle_topics_list)
    app.router.add_post('/voduploader/api/topics', handle_topic_create)
    app.router.add_patch('/voduploader/api/topics', handle_topic_update)
    app.router.add_delete('/voduploader/api/topics', handle_topic_delete)
    app.router.add_post('/voduploader/api/topics/alias', handle_topic_alias_create)
    app.router.add_delete('/voduploader/api/topics/alias', handle_topic_alias_delete)

    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    return app

if __name__ == '__main__':
    app = create_app()
    web.run_app(app, host='0.0.0.0', port=8080)
