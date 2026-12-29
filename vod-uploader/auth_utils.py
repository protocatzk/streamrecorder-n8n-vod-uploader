"""Reine Hilfsfunktionen fuer API-Auth, Cookie-Parsing und Topic-Links."""

from __future__ import annotations

import hmac
from urllib.parse import urlparse


def verify_internal_token(headers, expected_token: str | None, *, require_token: bool = False) -> bool:
    """Prueft Bearer- oder X-API-Token per constant-time Vergleich."""
    if not expected_token:
        return not require_token
    auth_header = headers.get("Authorization", "")
    token = ""
    if auth_header.lower().startswith("bearer "):
        token = auth_header[7:].strip()
    if not token:
        token = headers.get("X-API-Token", "").strip()
    if not token:
        return False
    return hmac.compare_digest(token, expected_token)


def is_same_origin_request(headers) -> bool:
    """Einfacher CSRF-Schutz fuer mutierende Dashboard-Requests anhand von Fetch-/Origin-Headern."""
    sec_fetch_site = (headers.get("Sec-Fetch-Site") or "").strip().lower()
    if sec_fetch_site and sec_fetch_site not in ("same-origin", "same-site", "none"):
        return False

    origin = (headers.get("Origin") or "").strip()
    if not origin or origin.lower() == "null":
        return origin.lower() != "null"

    origin_host = (urlparse(origin).netloc or "").strip().lower()
    if not origin_host:
        return False

    fwd_host = (headers.get("X-Forwarded-Host") or "").split(",")[0].strip().lower()
    req_host = (headers.get("Host") or "").strip().lower()
    allowed_hosts = {h for h in (fwd_host, req_host) if h}
    if not allowed_hosts:
        return True
    return origin_host in allowed_hosts


def parse_n8n_webhooks(raw: str) -> dict[str, str]:
    """Liest 'name=url,name=url' in ein Dict name -> Webhook-URL."""
    hooks: dict[str, str] = {}
    for entry in (raw or "").replace("\n", ",").split(","):
        entry = entry.strip()
        if not entry or "=" not in entry:
            continue
        name, url = entry.split("=", 1)
        name, url = name.strip(), url.strip()
        if name and url:
            hooks[name] = url
    return hooks


def read_netscape_cookie_header(file_path: str) -> str:
    """Liest eine Netscape-Cookie-Datei und baut einen HTTP Cookie-Header."""
    pairs: list[str] = []
    with open(file_path, "r", encoding="utf-8", errors="replace") as fh:
        for raw_line in fh:
            line = raw_line.rstrip("\r\n")
            if not line or line.startswith("#"):
                continue
            parts = line.split("\t")
            if len(parts) >= 7 and parts[5].strip():
                pairs.append(f"{parts[5].strip()}={parts[6]}")
    return "; ".join(pairs)


def build_topic_link(channel_username: str, chat_id: str, topic_id: int) -> str:
    username = (channel_username or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{topic_id}"
    chat_str = str(chat_id or "").strip()
    chat_num = chat_str[4:] if chat_str.startswith("-100") else chat_str.lstrip("-")
    return f"https://t.me/c/{chat_num}/{topic_id}"
