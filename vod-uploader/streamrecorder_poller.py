"""Nativer Streamrecorder-Poller als direkter Ersatz fuer die n8n-Workflows.

Ersetzt die 3 kopierten Streamrecorder-Workflows (ripperchieff, karpfenchieff,
karbfenchieff) sowie den separaten Error-Trigger-Workflow:
- Liest die Netscape-Cookie-Dateien direkt aus ytdlp/ (kein HTTP-Umweg).
- Laedt Target-Streamer von /userrecordings und fertige VODs von /api/user/recordingsv2.
- Unterstuetzt einen sicheren Shadow-Mode (loggt nur, was eingereiht wuerde).
- Meldet abgelaufene Cookies/Fehler direkt per on_cookie_alert Callback.
"""

from __future__ import annotations

import asyncio
import collections
import logging
import os
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import aiohttp

from auth_utils import read_netscape_cookie_header

logger = logging.getLogger("vod_uploader.streamrecorder")

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)
BASE_URL = "https://streamrecorder.io"
TARGETS_URL = f"{BASE_URL}/userrecordings"
RECORDINGS_API_URL = f"{BASE_URL}/api/user/recordingsv2"

_TARGET_ID_RE = re.compile(r'id="target-(\d+)"')
_TARGET_NAME_RE = re.compile(r'data-sr-target="([^"]*)"')
_TARGET_PLATFORM_RE = re.compile(r'data-sr-target-platform="([^"]*)"')
_LOGIN_PAGE_RE = re.compile(r"/_af/login|/login\b")


class StreamrecorderError(Exception):
    """Allgemeiner Fehler beim Polling von Streamrecorder."""


class TransientStreamrecorderError(StreamrecorderError):
    """Voruebergehender API-Fehler, der erneut versucht werden kann."""


class CookieExpiredError(StreamrecorderError):
    """Session-Cookie ist abgelaufen oder ungueltig."""


@dataclass(frozen=True)
class StreamrecorderTarget:
    target_id: str
    target_name: str
    platform: str


def parse_targets_html(html_text: str) -> list[StreamrecorderTarget]:
    """Extrahiert eindeutige Target-Streamer aus /userrecordings HTML."""
    if not html_text:
        raise StreamrecorderError("Streamrecorder: leere Antwort von /userrecordings")

    if "recordings-streamer-card" not in html_text:
        if _LOGIN_PAGE_RE.search(html_text):
            raise CookieExpiredError(
                "Streamrecorder: Login-Seite statt Aufnahmen - Session-Cookie abgelaufen?"
            )
        raise StreamrecorderError(
            "Streamrecorder: Target-Liste nicht gefunden (Cookie ungueltig oder Seitenlayout geaendert?)"
        )

    targets: list[StreamrecorderTarget] = []
    seen: set[str] = set()

    for chunk in html_text.split('<div class="recordings-streamer-card"')[1:]:
        end = chunk.find(">")
        tag = chunk[:end] if end >= 0 else chunk[:1200]
        id_match = _TARGET_ID_RE.search(tag)
        if not id_match:
            continue
        tid = id_match.group(1)
        if tid in seen:
            continue
        seen.add(tid)
        name_match = _TARGET_NAME_RE.search(tag)
        platform_match = _TARGET_PLATFORM_RE.search(tag)
        targets.append(
            StreamrecorderTarget(
                target_id=tid,
                target_name=name_match.group(1) if name_match else "",
                platform=platform_match.group(1) if platform_match else "",
            )
        )

    if not targets:
        raise StreamrecorderError("Streamrecorder: keine TargetIDs auf /userrecordings gefunden")

    return targets


def _is_not_downloaded(value) -> bool:
    if value is False:
        return True
    return str(value or "").strip().lower() == "false"


def extract_finished_videos(
    response_json: dict,
    cookie: str,
    account: str,
    chat_id: str | None = None,
) -> list[dict]:
    """Wandelt eine recordingsv2-Antwort in Upload-Job-Payloads um."""
    items = response_json.get("data") or []
    if not isinstance(items, list):
        return []

    videos: list[dict] = []
    for item in items:
        if not isinstance(item, dict):
            continue
        sources = item.get("sources") or []
        if (
            item.get("status") != "finished"
            or not _is_not_downloaded(item.get("downloaded"))
            or not sources
        ):
            continue
        best_source = sources[0]
        if not isinstance(best_source, dict):
            continue
        download_url = best_source.get("downloadlink")
        if not download_url:
            continue
        token = item.get("token")
        payload = {
            "source": "streamrecorder",
            "account": account,
            "recording_id": item.get("id"),
            "recorded_file_id": best_source.get("recordedfileid"),
            "streamer": item.get("target_name") or "",
            "target_id": item.get("targetid"),
            "title": item.get("streamtitle") or "No Title",
            "recorded_at": item.get("recorded_at") or "",
            "duration": item.get("duration_hr") or "N/A",
            "filesize_mb": round(float(best_source.get("filesize") or 0) / 1024 / 1024),
            "resolution": best_source.get("resolution") or "",
            "download_url": download_url,
            "thumbnail_url": item.get("thumb_large") or item.get("poster_small_270") or "",
            "platform": item.get("target_platform") or "tiktok",
            "category": item.get("streamcategory") or "",
            "max_viewers": item.get("max_viewercount") or 0,
            "avg_viewers": item.get("avg_viewercount") or 0,
            "deletion_time": best_source.get("deletiontime_hr") or "",
            "player_url": f"{BASE_URL}/userrecordings/recording/{token}" if token else "",
            "cookie": cookie,
        }
        if chat_id:
            payload["chat_id"] = chat_id
        videos.append(payload)

    return videos


class StreamrecorderPoller:
    """Periodischer Poller fuer einen oder mehrere Streamrecorder-Accounts."""

    def __init__(
        self,
        on_item: Callable[[dict], Awaitable[dict]],
        cookie_files: dict[str, str],
        cookies_dir: str,
        accounts: list[str] | None = None,
        interval_seconds: int = 900,
        limit_per_target: int = 10,
        request_timeout: int = 30,
        chat_id: str | None = None,
        enabled: bool = False,
        shadow_mode: bool = True,
        startup_delay: int = 30,
        on_cookie_alert: Callable[[str, str, str], Awaitable[bool]] | None = None,
    ) -> None:
        self.on_item = on_item
        self.on_cookie_alert = on_cookie_alert
        self.cookie_files = dict(cookie_files)
        self.cookies_dir = cookies_dir
        configured = [a.strip().lower() for a in (accounts or list(cookie_files)) if a.strip()]
        self.accounts = [a for a in configured if a in self.cookie_files]
        self.interval = max(60, int(interval_seconds))
        self.limit_per_target = max(1, min(100, int(limit_per_target)))
        self.request_timeout = max(5, int(request_timeout))
        self.chat_id = chat_id
        self.enabled = enabled
        self.shadow_mode = shadow_mode
        self.startup_delay = max(0, int(startup_delay))

        self._lock = asyncio.Lock()
        self._task: asyncio.Task | None = None
        self._manual_task: asyncio.Task | None = None
        self._stopping = False
        self.last_poll_started: float | None = None
        self.last_poll_finished: float | None = None
        self.last_trigger = ""
        self.last_error: str | None = None
        self.last_summary: dict = {}
        self._account_status: dict[str, dict] = {}
        self._recent: collections.deque = collections.deque(maxlen=20)
        self._totals = {
            "found": 0,
            "enqueued": 0,
            "duplicates": 0,
            "shadow": 0,
            "errors": 0,
        }

    def start(self) -> None:
        self._stopping = False
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self._loop())

    def stop(self) -> None:
        self._stopping = True
        for task in (self._task, self._manual_task):
            if task and not task.done():
                task.cancel()

    def trigger(self) -> bool:
        if self._lock.locked():
            return False
        if self._manual_task and not self._manual_task.done():
            return False
        self._manual_task = asyncio.create_task(self.poll(trigger="manual"))
        return True

    async def _loop(self) -> None:
        try:
            if self.startup_delay:
                await asyncio.sleep(self.startup_delay)
            while not self._stopping:
                started = time.time()
                try:
                    await self.poll(trigger="auto")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.error("Streamrecorder-Poll fehlgeschlagen: %s", exc, exc_info=True)
                elapsed = time.time() - started
                await asyncio.sleep(max(0.0, self.interval - elapsed))
        except asyncio.CancelledError:
            logger.info("Streamrecorder-Poller gestoppt.")

    async def _alert(self, account: str, title: str, details: str) -> None:
        if not self.on_cookie_alert:
            return
        try:
            await self.on_cookie_alert(
                f"streamrecorder_poller:{account}",
                title,
                details,
            )
        except Exception as exc:
            logger.warning("Konnte Streamrecorder-Alert nicht senden: %s", exc)

    def _load_cookie(self, account: str) -> str:
        filename = self.cookie_files[account]
        cookie_path = os.path.join(self.cookies_dir, filename)
        if not os.path.exists(cookie_path):
            raise CookieExpiredError(f"Cookie-Datei fehlt: {filename}")
        cookie_str = read_netscape_cookie_header(cookie_path)
        if not cookie_str:
            raise CookieExpiredError(f"Keine Cookies aus {filename} lesbar")
        return cookie_str

    async def _retry_request(self, operation: Callable[[], Awaitable], label: str):
        for attempt in range(3):
            try:
                return await operation()
            except (TransientStreamrecorderError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                if attempt == 2:
                    raise
                delay = 5 * (2 ** attempt)
                logger.warning("Streamrecorder %s: %s; erneuter Versuch in %ds", label, exc, delay)
                await asyncio.sleep(delay)

    async def _fetch_targets(self, session: aiohttp.ClientSession, cookie: str) -> list[StreamrecorderTarget]:
        headers = {
            "Cookie": cookie,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Referer": TARGETS_URL,
            "User-Agent": USER_AGENT,
        }
        async with session.get(TARGETS_URL, headers=headers) as resp:
            body = await resp.text()
            if resp.status in (401, 403):
                raise CookieExpiredError(f"/userrecordings HTTP {resp.status}")
            if resp.status in (429, 500, 502, 503, 504):
                raise TransientStreamrecorderError(f"/userrecordings HTTP {resp.status}")
            if resp.status >= 400:
                raise StreamrecorderError(f"/userrecordings HTTP {resp.status}")
            return parse_targets_html(body)

    async def _fetch_recordings(
        self,
        session: aiohttp.ClientSession,
        cookie: str,
        target_id: str,
    ) -> dict:
        headers = {
            "Cookie": cookie,
            "Accept": "application/json",
            "Referer": TARGETS_URL,
            "User-Agent": USER_AGENT,
        }
        params = {
            "targetid": target_id,
            "offset": "0",
            "limit": str(self.limit_per_target),
            "sortby": "id",
            "sortdir": "desc",
        }
        async with session.get(RECORDINGS_API_URL, headers=headers, params=params) as resp:
            if resp.status in (401, 403):
                raise CookieExpiredError(f"/api/user/recordingsv2 HTTP {resp.status}")
            if resp.status in (429, 500, 502, 503, 504):
                raise TransientStreamrecorderError(
                    f"/api/user/recordingsv2 (target {target_id}) HTTP {resp.status}"
                )
            if resp.status >= 400:
                raise StreamrecorderError(
                    f"/api/user/recordingsv2 (target {target_id}) HTTP {resp.status}"
                )
            return await resp.json()

    async def _poll_account(
        self,
        session: aiohttp.ClientSession,
        account: str,
        seen_recording_ids: set[str],
    ) -> dict:
        now = int(time.time())
        acc_summary = {
            "account": account,
            "ok": False,
            "targets": 0,
            "found": 0,
            "enqueued": 0,
            "duplicates": 0,
            "shadow": 0,
            "error": None,
            "checked_at": now,
        }
        try:
            cookie = self._load_cookie(account)
            targets = await self._retry_request(lambda: self._fetch_targets(session, cookie), "Targets")
            acc_summary["targets"] = len(targets)

            target_errors = []
            for target in targets:
                if self._stopping:
                    break
                try:
                    data = await self._retry_request(
                        lambda: self._fetch_recordings(session, cookie, target.target_id),
                        f"Target {target.target_id}",
                    )
                except CookieExpiredError:
                    raise
                except (StreamrecorderError, aiohttp.ClientError, asyncio.TimeoutError) as exc:
                    target_errors.append(f"Target {target.target_id}: {type(exc).__name__}: {exc}")
                    logger.warning("Streamrecorder[%s]: %s", account, target_errors[-1])
                    continue
                videos = extract_finished_videos(
                    data,
                    cookie=cookie,
                    account=account,
                    chat_id=self.chat_id,
                )
                for video in videos:
                    rec_id = str(video.get("recording_id") or "")
                    if rec_id and rec_id in seen_recording_ids:
                        acc_summary["duplicates"] += 1
                        continue
                    if rec_id:
                        seen_recording_ids.add(rec_id)
                    acc_summary["found"] += 1

                    if self.shadow_mode:
                        acc_summary["shadow"] += 1
                        logger.info(
                            "[SHADOW][%s] Wuerde einreihen: %s - '%s' (ID: %s, %s MB)",
                            account,
                            video.get("streamer"),
                            video.get("title"),
                            rec_id,
                            video.get("filesize_mb"),
                        )
                        self._recent.appendleft({
                            "time": now,
                            "account": account,
                            "streamer": video.get("streamer"),
                            "title": video.get("title"),
                            "recording_id": rec_id,
                            "status": "shadow",
                        })
                        continue

                    result = await self.on_item(video)
                    res_status = str((result or {}).get("status") or "").lower()
                    if res_status == "duplicate":
                        acc_summary["duplicates"] += 1
                        self._recent.appendleft({
                            "time": now,
                            "account": account,
                            "streamer": video.get("streamer"),
                            "title": video.get("title"),
                            "recording_id": rec_id,
                            "status": "duplicate",
                        })
                    else:
                        acc_summary["enqueued"] += 1
                        self._recent.appendleft({
                            "time": now,
                            "account": account,
                            "streamer": video.get("streamer"),
                            "title": video.get("title"),
                            "recording_id": rec_id,
                            "status": "enqueued",
                        })

            if target_errors:
                acc_summary["error"] = "; ".join(target_errors)
                await self._alert(account, f"Streamrecorder-Poller Fehler ({account})", acc_summary["error"])
            else:
                acc_summary["ok"] = True
        except CookieExpiredError as exc:
            acc_summary["error"] = str(exc)
            logger.warning("Streamrecorder[%s]: Cookie-Problem: %s", account, exc)
            await self._alert(
                account,
                f"Streamrecorder-Cookie abgelaufen ({account})",
                str(exc),
            )
        except Exception as exc:
            acc_summary["error"] = f"{type(exc).__name__}: {exc}"
            logger.error("Streamrecorder[%s]: Poll fehlgeschlagen: %s", account, exc, exc_info=True)
            await self._alert(
                account,
                f"Streamrecorder-Poller Fehler ({account})",
                acc_summary["error"],
            )

        self._account_status[account] = acc_summary
        return acc_summary

    async def poll(self, trigger: str = "auto") -> dict:
        if self._lock.locked():
            return {"status": "busy"}

        async with self._lock:
            started = time.time()
            self.last_poll_started = started
            self.last_trigger = trigger
            self.last_error = None
            summary = {
                "status": "ok",
                "trigger": trigger,
                "shadow_mode": self.shadow_mode,
                "started_at": started,
                "accounts": len(self.accounts),
                "targets": 0,
                "found": 0,
                "enqueued": 0,
                "duplicates": 0,
                "shadow": 0,
                "errors": 0,
            }
            if not self.accounts:
                self.last_error = "Keine Streamrecorder-Accounts konfiguriert"
                summary["status"] = "no_accounts"
                self.last_poll_finished = time.time()
                self.last_summary = summary
                return summary

            seen_ids: set[str] = set()
            timeout = aiohttp.ClientTimeout(total=self.request_timeout)
            try:
                async with aiohttp.ClientSession(timeout=timeout) as session:
                    for account in self.accounts:
                        if self._stopping:
                            break
                        res = await self._poll_account(session, account, seen_ids)
                        summary["targets"] += res["targets"]
                        summary["found"] += res["found"]
                        summary["enqueued"] += res["enqueued"]
                        summary["duplicates"] += res["duplicates"]
                        summary["shadow"] += res["shadow"]
                        if not res["ok"]:
                            summary["errors"] += 1
                            self.last_error = f"{account}: {res['error']}"

                for k in ("found", "enqueued", "duplicates", "shadow", "errors"):
                    self._totals[k] += summary[k]

                logger.info(
                    "Streamrecorder-Poll beendet (%s%s): %d Accounts, %d Targets, %d gefunden, "
                    "%d eingereiht, %d Shadow, %d Duplikate, %d Fehler.",
                    trigger,
                    ", SHADOW" if self.shadow_mode else "",
                    summary["accounts"],
                    summary["targets"],
                    summary["found"],
                    summary["enqueued"],
                    summary["shadow"],
                    summary["duplicates"],
                    summary["errors"],
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.last_error = f"{type(exc).__name__}: {exc}"
                summary["status"] = "error"
                summary["error"] = self.last_error
                logger.error("Streamrecorder-Poll abgebrochen: %s", exc, exc_info=True)
            finally:
                summary["finished_at"] = time.time()
                self.last_poll_finished = summary["finished_at"]
                self.last_summary = summary
            return summary

    def status(self) -> dict:
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "running": self._lock.locked(),
            "interval_seconds": self.interval,
            "accounts": [
                self._account_status.get(
                    acc,
                    {"account": acc, "ok": None, "targets": 0, "error": None, "checked_at": None},
                )
                for acc in self.accounts
            ],
            "last_poll_started": self.last_poll_started,
            "last_poll_finished": self.last_poll_finished,
            "last_trigger": self.last_trigger,
            "last_error": self.last_error,
            "last_summary": self.last_summary,
            "totals": dict(self._totals),
            "recent": list(self._recent),
        }

    def summary(self) -> dict:
        return {
            "enabled": self.enabled,
            "shadow_mode": self.shadow_mode,
            "running": self._lock.locked(),
            "interval_seconds": self.interval,
            "accounts": len(self.accounts),
            "last_poll_finished": self.last_poll_finished,
            "last_error": self.last_error,
            "totals": dict(self._totals),
        }
