"""Cookie-Verwaltung, Format-Validierung und dynamische Streamrecorder-Accounts (#10, #16).

- Unterstuetzt Netscape cookies.txt, rohe HTTP-Cookie-Header und Browser-JSON-Exporte.
- Schreibt Dateien atomar mit sicheren Dateirechten (0640).
- Persistiert dynamische Streamrecorder-Accounts in SQLite (kv_meta) oder JSON.
- Gibt niemals Cookie-Werte an API oder Logs zurueck.
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
import time
from typing import Any

logger = logging.getLogger("vod_uploader.cookies")

META_KEY = "streamrecorder_accounts"
MAX_COOKIE_BYTES = 256 * 1024  # 256 KiB
COOKIE_FILE_MODE = 0o640
EXPIRING_SOON_SECONDS = 48 * 3600

_ACCOUNT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,39}$")
_CONTROL_CHAR_RE = re.compile(r"[\r\n\x00]")

NOTUBE_ACCOUNT_ID = "notube"
STREAMRECORDER_DOMAIN = "streamrecorder.io"
NOTUBE_DOMAIN = "notube.cc"


def normalize_account_name(raw: str) -> str:
    name = str(raw or "").strip().lower()
    if not _ACCOUNT_NAME_RE.match(name):
        raise ValueError(
            "Account-Name darf nur Kleinbuchstaben, Ziffern, '-' und '_' enthalten (2–40 Zeichen)."
        )
    if name == NOTUBE_ACCOUNT_ID:
        raise ValueError("'notube' ist reserviert und kann nicht als Streamrecorder-Account angelegt werden.")
    return name


def _safe_cookie_filename(account: str) -> str:
    safe = normalize_account_name(account)
    return f"streamrecorder.{safe}.txt"


def _domain_matches(cookie_domain: str, target_domain: str) -> bool:
    cd = str(cookie_domain or "").strip().lower().lstrip(".")
    td = str(target_domain or "").strip().lower().lstrip(".")
    if not cd or not td:
        return False
    return cd == td or cd.endswith("." + td)


def _validate_pair(name: str, value: str) -> tuple[str, str]:
    n = str(name or "").strip()
    v = str(value if value is not None else "")
    if not n:
        raise ValueError("Leerer Cookie-Name gefunden.")
    if _CONTROL_CHAR_RE.search(n) or _CONTROL_CHAR_RE.search(v):
        raise ValueError("Ungültige Steuerzeichen im Cookie-Inhalt.")
    if ";" in n or "=" in n:
        raise ValueError(f"Ungültiges Zeichen im Cookie-Namen '{n[:30]}'.")
    return n, v


def _format_netscape_line(
    domain: str,
    include_subdomains: bool,
    path: str,
    secure: bool,
    expiry: int,
    name: str,
    value: str,
) -> str:
    d = str(domain or "").strip()
    if _CONTROL_CHAR_RE.search(d) or "\t" in d:
        raise ValueError("Ungültige Domain im Cookie-Inhalt.")
    p = str(path or "/").strip() or "/"
    if _CONTROL_CHAR_RE.search(p) or "\t" in p:
        raise ValueError("Ungültiger Pfad im Cookie-Inhalt.")
    n, v = _validate_pair(name, value)
    if "\t" in n or "\t" in v:
        raise ValueError("Ungültiges Tab-Zeichen in Cookie-Name oder -Wert.")
    flag = "TRUE" if include_subdomains else "FALSE"
    sec = "TRUE" if secure else "FALSE"
    exp = max(0, int(expiry or 0))
    return f"{d}\t{flag}\t{p}\t{sec}\t{exp}\t{n}\t{v}"


def parse_and_normalize_cookies(
    raw_content: str,
    target_domain: str,
) -> tuple[str, dict[str, Any]]:
    """Validiert Netscape-TXT, JSON-Export oder rohen Cookie-Header und liefert Netscape-TXT.

    Gibt ``(netscape_text, metadata)`` zurueck. Enthaelt keine Cookie-Werte in ``metadata``.
    """
    if raw_content is None:
        raise ValueError("Kein Cookie-Inhalt übergeben.")
    text = str(raw_content).lstrip("\ufeff").strip()
    if not text:
        raise ValueError("Cookie-Inhalt ist leer.")
    if len(text.encode("utf-8")) > MAX_COOKIE_BYTES:
        raise ValueError(f"Cookie-Datei ist zu groß (max. {MAX_COOKIE_BYTES // 1024} KiB).")

    lines_out: list[str] = ["# Netscape HTTP Cookie File"]
    fmt = "unknown"
    cookie_count = 0
    matching_count = 0
    expiries: list[int] = []
    matching_expiries: list[int] = []

    def record_meta(domain: str, exp: int) -> None:
        nonlocal cookie_count, matching_count
        cookie_count += 1
        matched = _domain_matches(domain, target_domain)
        if matched:
            matching_count += 1
        if exp > 0:
            expiries.append(exp)
            if matched:
                matching_expiries.append(exp)

    # 1. JSON-Array (Browser-Extensions wie Cookie-Editor)
    if text.startswith("[") or (text.startswith("{") and '"cookies"' in text):
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Ungültiges JSON-Cookie-Format: {exc}") from exc
        items = parsed.get("cookies") if isinstance(parsed, dict) else parsed
        if not isinstance(items, list):
            raise ValueError("JSON-Cookie-Export muss eine Liste sein.")
        fmt = "json"
        for entry in items:
            if not isinstance(entry, dict):
                continue
            domain = str(entry.get("domain") or f".{target_domain}").strip()
            name = str(entry.get("name") or "").strip()
            value = str(entry.get("value") if entry.get("value") is not None else "")
            if not name:
                continue
            path = str(entry.get("path") or "/").strip() or "/"
            secure = bool(entry.get("secure", True))
            raw_exp = entry.get("expirationDate", entry.get("expires", 0))
            try:
                exp = int(float(raw_exp)) if raw_exp not in (None, "") else 0
            except (TypeError, ValueError):
                exp = 0
            inc_sub = domain.startswith(".")
            lines_out.append(_format_netscape_line(domain, inc_sub, path, secure, exp, name, value))
            record_meta(domain, exp)
    # 2. Netscape cookies.txt (Tab-separiert, min. 7 Spalten)
    elif "\t" in text:
        fmt = "netscape"
        for raw_line in text.splitlines():
            line = raw_line.rstrip("\r\n")
            if not line.strip():
                continue
            http_only = False
            if line.startswith("#HttpOnly_"):
                http_only = True
                line = line[len("#HttpOnly_"):]
            elif line.lstrip().startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) < 7:
                continue
            domain, flag, path, sec, exp_str, name, value = parts[:7]
            domain = domain.strip()
            name = name.strip()
            if not domain or not name:
                continue
            try:
                exp = int(float(exp_str.strip())) if exp_str.strip() else 0
            except ValueError:
                exp = 0
            inc_sub = flag.strip().upper() == "TRUE"
            secure = sec.strip().upper() == "TRUE"
            formatted = _format_netscape_line(domain, inc_sub, path, secure, exp, name, value)
            if http_only:
                formatted = "#HttpOnly_" + formatted
            lines_out.append(formatted)
            record_meta(domain, exp)
    # 3. Roher HTTP Cookie-Header ("name=val; name2=val2")
    else:
        fmt = "header"
        cleaned = re.sub(r"^\s*cookie\s*:\s*", "", text, flags=re.IGNORECASE)
        if "\n" in cleaned or "\r" in cleaned:
            cleaned = "; ".join(part.strip().rstrip(";") for part in cleaned.splitlines() if part.strip())
        for chunk in cleaned.split(";"):
            part = chunk.strip()
            if not part or "=" not in part:
                continue
            name, value = part.split("=", 1)
            domain = f".{target_domain}"
            lines_out.append(_format_netscape_line(domain, True, "/", True, 0, name, value))
            record_meta(domain, 0)

    if cookie_count == 0:
        raise ValueError(
            "Keine gültigen Cookies erkannt. Bitte Netscape cookies.txt, JSON-Export oder Cookie-Header einfügen."
        )
    if matching_count == 0:
        raise ValueError(
            f"Keine Cookies für Domain '{target_domain}' gefunden (erkannt: {cookie_count} für andere Domains)."
        )

    now = time.time()
    relevant_expiries = matching_expiries or expiries
    future_expiries = [e for e in relevant_expiries if e > now]
    # Falls Cookies ein Ablaufdatum besitzen, ist das spaeteste ablaufende Cookie (Session)
    # oder das frueheste bald ablaufende Cookie relevant.
    expires_at = max(relevant_expiries) if relevant_expiries else None
    all_expired = bool(relevant_expiries) and not future_expiries

    meta = {
        "format": fmt,
        "cookie_count": cookie_count,
        "matching_domain_count": matching_count,
        "target_domain": target_domain,
        "expires_at": expires_at,
        "all_expired": all_expired,
    }
    return "\n".join(lines_out) + "\n", meta


def inspect_cookie_file(file_path: str, target_domain: str) -> dict[str, Any]:
    """Analysiert eine gespeicherte Netscape-Cookie-Datei ohne Cookie-Werte zu leaken."""
    info: dict[str, Any] = {
        "filename": os.path.basename(file_path),
        "target_domain": target_domain,
        "exists": False,
        "readable": False,
        "size_bytes": 0,
        "mtime": None,
        "age_human": "–",
        "mode": None,
        "cookie_count": 0,
        "matching_domain_count": 0,
        "expires_at": None,
        "expired": False,
        "expiring_soon": False,
    }
    if not file_path or not os.path.exists(file_path):
        return info

    try:
        st = os.stat(file_path)
        info["exists"] = True
        info["size_bytes"] = int(st.st_size)
        info["mtime"] = int(st.st_mtime)
        info["mode"] = oct(st.st_mode & 0o777)
        age_sec = max(0.0, time.time() - st.st_mtime)
        if age_sec < 3600:
            info["age_human"] = f"{int(age_sec // 60)}m alt"
        elif age_sec < 86400:
            info["age_human"] = f"{int(age_sec // 3600)}h alt"
        else:
            info["age_human"] = f"{int(age_sec // 86400)}d alt"
    except OSError:
        return info

    try:
        with open(file_path, "r", encoding="utf-8", errors="replace") as fh:
            raw = fh.read(MAX_COOKIE_BYTES + 1)
        info["readable"] = True
    except OSError:
        return info

    try:
        _, meta = parse_and_normalize_cookies(raw, target_domain)
        info["cookie_count"] = meta["cookie_count"]
        info["matching_domain_count"] = meta["matching_domain_count"]
        info["expires_at"] = meta["expires_at"]
        info["expired"] = meta["all_expired"]
        exp = meta["expires_at"]
        if exp and not meta["all_expired"] and (exp - time.time()) < EXPIRING_SOON_SECONDS:
            info["expiring_soon"] = True
    except ValueError as exc:
        info["parse_error"] = str(exc)

    return info


class CookieManager:
    """Verwaltet Cookie-Dateien, dynamische Streamrecorder-Accounts und Ampel-Status."""

    def __init__(
        self,
        *,
        cookies_dir: str,
        state_dir: str,
        notube_cookies_file: str,
        default_sr_cookie_files: dict[str, str],
        initial_sr_accounts: list[str] | None = None,
        db: Any = None,
    ) -> None:
        self.cookies_dir = os.path.abspath(cookies_dir)
        self.state_dir = os.path.abspath(state_dir)
        self.notube_cookies_file = os.path.abspath(notube_cookies_file)
        self.accounts_file = os.path.join(self.state_dir, "streamrecorder_accounts.json")
        self.db = db
        self._lock = threading.RLock()
        self._default_sr_files = {k.strip().lower(): v for k, v in default_sr_cookie_files.items() if k.strip()}
        self._initial_sr_accounts = [
            a.strip().lower() for a in (initial_sr_accounts or list(self._default_sr_files)) if a.strip()
        ]
        self._sr_cookie_files: dict[str, str] = self._load_accounts()
        self._check_results: dict[str, dict[str, Any]] = {}
        self._file_info_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}

    def _load_accounts(self) -> dict[str, str]:
        raw: Any = None
        if self.db is not None and hasattr(self.db, "get_meta"):
            try:
                text = self.db.get_meta(META_KEY)
                if text:
                    raw = json.loads(text)
            except Exception as exc:
                logger.warning("Konnte Streamrecorder-Accounts nicht aus SQLite laden: %s", exc)
        elif os.path.exists(self.accounts_file):
            try:
                with open(self.accounts_file, "r", encoding="utf-8") as fh:
                    raw = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Konnte Streamrecorder-Accounts nicht aus %s laden: %s", self.accounts_file, exc)

        if isinstance(raw, dict):
            cleaned: dict[str, str] = {}
            for acc, filename in raw.items():
                try:
                    norm = normalize_account_name(acc)
                except ValueError:
                    continue
                fname = os.path.basename(str(filename or "").strip())
                if not fname:
                    fname = _safe_cookie_filename(norm)
                cleaned[norm] = fname
            if cleaned:
                return cleaned

        # Default-Seed aus Code + ENV
        seeded: dict[str, str] = {}
        for acc in self._initial_sr_accounts:
            try:
                norm = normalize_account_name(acc)
            except ValueError:
                continue
            seeded[norm] = self._default_sr_files.get(norm, _safe_cookie_filename(norm))
        for acc, fname in self._default_sr_files.items():
            if acc not in seeded:
                seeded[acc] = fname
        return seeded

    def _save_accounts(self) -> None:
        payload = json.dumps(self._sr_cookie_files, ensure_ascii=False, indent=2)
        if self.db is not None and hasattr(self.db, "set_meta"):
            try:
                self.db.set_meta(META_KEY, payload)
                return
            except Exception as exc:
                logger.warning("Konnte Streamrecorder-Accounts nicht in SQLite speichern: %s", exc)
        os.makedirs(self.state_dir, exist_ok=True)
        tmp_path = f"{self.accounts_file}.tmp"
        with open(tmp_path, "w", encoding="utf-8") as fh:
            fh.write(payload)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_path, self.accounts_file)

    @property
    def sr_cookie_files(self) -> dict[str, str]:
        with self._lock:
            return dict(self._sr_cookie_files)

    @property
    def sr_accounts(self) -> list[str]:
        with self._lock:
            return list(self._sr_cookie_files.keys())

    def resolve_path(self, account: str) -> tuple[str, str]:
        """Liefert (absoluten_pfad, target_domain) mit Path-Traversal-Schutz."""
        acc = str(account or "").strip().lower()
        if acc == NOTUBE_ACCOUNT_ID:
            return self.notube_cookies_file, NOTUBE_DOMAIN
        with self._lock:
            filename = self._sr_cookie_files.get(acc)
        if not filename:
            raise KeyError(f"Unbekannter Account: '{acc}'.")
        safe_name = os.path.basename(filename)
        base = os.path.realpath(self.cookies_dir)
        target = os.path.realpath(os.path.join(base, safe_name))
        if os.path.commonpath([base, target]) != base:
            raise ValueError("Ungültiger Cookie-Dateipfad.")
        return target, STREAMRECORDER_DOMAIN

    def is_dir_writable(self) -> bool:
        try:
            if not os.path.isdir(self.cookies_dir):
                return False
            return os.access(self.cookies_dir, os.W_OK | os.X_OK)
        except OSError:
            return False

    def _write_file_atomic(self, target_path: str, content: str) -> None:
        parent = os.path.dirname(target_path)
        os.makedirs(parent, exist_ok=True)
        tmp_path = f"{target_path}.tmp.{os.getpid()}"
        try:
            fd = os.open(tmp_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, COOKIE_FILE_MODE)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(content)
                fh.flush()
                os.fsync(fh.fileno())
            try:
                os.chmod(tmp_path, COOKIE_FILE_MODE)
            except OSError:
                pass
            os.replace(tmp_path, target_path)
        except OSError as exc:
            try:
                if os.path.exists(tmp_path):
                    os.unlink(tmp_path)
            except OSError:
                pass
            raise PermissionError(
                f"Cookie-Verzeichnis nicht beschreibbar ({exc.strerror or exc}). "
                "Bitte in docker-compose.yml './ytdlp:/app/ytdlp' ohne ':ro' mounten."
            ) from exc

    def save_cookie(self, account: str, raw_content: str) -> dict[str, Any]:
        """Validiert, normalisiert und schreibt eine Cookie-Datei mit Rechten 0640."""
        target_path, domain = self.resolve_path(account)
        normalized, meta = parse_and_normalize_cookies(raw_content, domain)
        self._write_file_atomic(target_path, normalized)
        logger.info(
            "Cookies aktualisiert fuer '%s' (%s, %d Cookies, %d passend fuer %s, mode=0640).",
            account,
            meta["format"],
            meta["cookie_count"],
            meta["matching_domain_count"],
            domain,
        )
        return meta

    def add_account(self, account: str, raw_content: str | None = None) -> tuple[str, dict[str, Any] | None]:
        """Fuegt einen neuen Streamrecorder-Account hinzu und speichert optional sofort Cookies."""
        norm = normalize_account_name(account)
        with self._lock:
            if norm in self._sr_cookie_files:
                raise ValueError(f"Account '{norm}' existiert bereits.")
            filename = self._default_sr_files.get(norm, _safe_cookie_filename(norm))
            meta: dict[str, Any] | None = None
            if raw_content and str(raw_content).strip():
                normalized, meta = parse_and_normalize_cookies(raw_content, STREAMRECORDER_DOMAIN)
                target_path = os.path.join(os.path.realpath(self.cookies_dir), os.path.basename(filename))
                self._write_file_atomic(target_path, normalized)
            self._sr_cookie_files[norm] = filename
            self._save_accounts()
        logger.info("Streamrecorder-Account '%s' hinzugefuegt (%s).", norm, filename)
        return norm, meta

    def remove_account(self, account: str, *, delete_file: bool = False) -> bool:
        """Entfernt einen Streamrecorder-Account (nicht 'notube')."""
        norm = str(account or "").strip().lower()
        if norm == NOTUBE_ACCOUNT_ID:
            raise ValueError("'notube' kann nicht entfernt werden.")
        with self._lock:
            filename = self._sr_cookie_files.pop(norm, None)
            if filename is None:
                raise KeyError(f"Account '{norm}' nicht gefunden.")
            self._save_accounts()
            self._check_results.pop(norm, None)
        removed_file = False
        if delete_file:
            base = os.path.realpath(self.cookies_dir)
            target = os.path.realpath(os.path.join(base, os.path.basename(filename)))
            if os.path.commonpath([base, target]) == base and os.path.exists(target):
                try:
                    os.unlink(target)
                    removed_file = True
                except OSError as exc:
                    logger.warning("Konnte Cookie-Datei %s nicht loeschen: %s", target, exc)
        logger.info("Streamrecorder-Account '%s' entfernt (Datei geloescht: %s).", norm, removed_file)
        return removed_file

    def record_check_result(self, account: str, *, ok: bool | None, message: str, extra: dict[str, Any] | None = None) -> None:
        acc = str(account or "").strip().lower()
        self._check_results[acc] = {
            "ok": ok,
            "message": str(message or "")[:240],
            "checked_at": int(time.time()),
            **(extra or {}),
        }

    def _compute_light(self, info: dict[str, Any], check: dict[str, Any] | None) -> tuple[str, str]:
        if not info["exists"] or not info["readable"] or info["size_bytes"] <= 0:
            return "red", "Cookie-Datei fehlt oder ist leer"
        if info.get("parse_error"):
            return "red", info["parse_error"]
        if info.get("expired"):
            return "red", "Cookies abgelaufen"
        if check is not None:
            if check.get("ok") is False:
                return "red", check.get("message") or "Live-Check fehlgeschlagen"
            if check.get("ok") is True:
                if info.get("expiring_soon"):
                    return "yellow", "Gültig, läuft bald ab (< 48h)"
                return "green", check.get("message") or "Gültig"
        if info.get("expiring_soon"):
            return "yellow", "Läuft bald ab (< 48h)"
        return "yellow", "Vorhanden (noch nicht live geprüft)"

    def _get_cached_file_info(self, path: str, domain: str) -> dict[str, Any]:
        if not path or not os.path.exists(path):
            self._file_info_cache.pop(path, None)
            return inspect_cookie_file(path, domain)
        try:
            st = os.stat(path)
            sig = (int(st.st_mtime_ns), int(st.st_size))
        except OSError:
            self._file_info_cache.pop(path, None)
            return inspect_cookie_file(path, domain)
        cached = self._file_info_cache.get(path)
        if cached and cached[0] == sig:
            # Alter & Ablauf dynamisch aktualisieren, ohne die Datei neu zu parsen
            info = dict(cached[1])
            age_sec = max(0.0, time.time() - st.st_mtime)
            if age_sec < 3600:
                info["age_human"] = f"{int(age_sec // 60)}m alt"
            elif age_sec < 86400:
                info["age_human"] = f"{int(age_sec // 3600)}h alt"
            else:
                info["age_human"] = f"{int(age_sec // 86400)}d alt"
            exp = info.get("expires_at")
            now = time.time()
            info["expired"] = bool(exp and exp <= now)
            info["expiring_soon"] = bool(exp and exp > now and (exp - now) < EXPIRING_SOON_SECONDS)
            return info
        info = inspect_cookie_file(path, domain)
        self._file_info_cache[path] = (sig, dict(info))
        return info

    def status_entry(self, account: str) -> dict[str, Any]:
        acc = str(account or "").strip().lower()
        path, domain = self.resolve_path(acc)
        info = self._get_cached_file_info(path, domain)
        check = self._check_results.get(acc)
        light, status_text = self._compute_light(info, check)
        return {
            "account": acc,
            "kind": "notube" if acc == NOTUBE_ACCOUNT_ID else "streamrecorder",
            "removable": acc != NOTUBE_ACCOUNT_ID,
            "light": light,
            "status_text": status_text,
            **info,
            "check": check,
        }

    def status(self) -> dict[str, Any]:
        accounts_list = self.sr_accounts + [NOTUBE_ACCOUNT_ID]
        entries = [self.status_entry(acc) for acc in accounts_list]
        return {
            "cookies_dir": self.cookies_dir,
            "writable": self.is_dir_writable(),
            "accounts": entries,
            "summary": {
                "total": len(entries),
                "green": sum(1 for e in entries if e["light"] == "green"),
                "yellow": sum(1 for e in entries if e["light"] == "yellow"),
                "red": sum(1 for e in entries if e["light"] == "red"),
            },
        }
