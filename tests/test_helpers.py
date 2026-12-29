"""Isolierte Ladehelfer fuer Regressionstests.

Stellt sicher, dass Tests niemals echte Produktionsdateien, .env-Dateien
oder Netzwerkdienste beruehren.
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import sys
import tempfile
import types
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
VOD_DIR = str(REPO_ROOT / "vod-uploader")
if VOD_DIR not in sys.path:
    sys.path.insert(0, VOD_DIR)


def _ensure_stub(name: str, module: types.ModuleType) -> None:
    if name not in sys.modules:
        sys.modules[name] = module


def _is_missing(name: str) -> bool:
    if name in sys.modules:
        return False
    return importlib.util.find_spec(name) is None


def install_dependency_stubs() -> None:
    """Installiert leichtgewichtige Stubs, falls Laufzeitpakete fehlen."""
    if _is_missing("dotenv"):
        dotenv_mod = types.ModuleType("dotenv")
        dotenv_mod.load_dotenv = lambda *a, **kw: False
        dotenv_mod.find_dotenv = lambda *a, **kw: ""
        _ensure_stub("dotenv", dotenv_mod)

    if _is_missing("feedparser"):
        fp_mod = types.ModuleType("feedparser")
        fp_mod.parse = lambda *a, **kw: types.SimpleNamespace(entries=[], feed={}, bozo=False)
        _ensure_stub("feedparser", fp_mod)

    if _is_missing("aiohttp"):
        aiohttp_mod = types.ModuleType("aiohttp")

        class _FakeResponse:
            def __init__(self, body=None, status=200, text=None, content_type=None, headers=None, path=None):
                self.body = body
                self.status = status
                self.text = text
                self.content_type = content_type
                self.headers = dict(headers or {})
                self.path = path
                self.cookies = {}

            def set_cookie(self, name, value, **kwargs):
                self.cookies[name] = (value, kwargs)

            def del_cookie(self, name, **kwargs):
                self.cookies.pop(name, None)

        web_mod = types.ModuleType("aiohttp.web")
        web_mod.Response = lambda text="", body=None, status=200, content_type=None, headers=None, **kw: _FakeResponse(
            text=text, body=body, status=status, content_type=content_type, headers=headers
        )
        web_mod.FileResponse = lambda path, status=200, headers=None, **kw: _FakeResponse(
            path=path, status=status, headers=headers
        )
        web_mod.json_response = lambda data, status=200, headers=None, **kw: _FakeResponse(
            body=data, status=status, headers=headers
        )
        web_mod.StreamResponse = object
        web_mod.HTTPFound = type("HTTPFound", (Exception,), {})

        class _FakeRouter:
            def __init__(self):
                self.routes = []

            def add_get(self, path, handler):
                self.routes.append(("GET", path, handler))

            def add_post(self, path, handler):
                self.routes.append(("POST", path, handler))

            def add_patch(self, path, handler):
                self.routes.append(("PATCH", path, handler))

            def add_delete(self, path, handler):
                self.routes.append(("DELETE", path, handler))

            def add_static(self, prefix, path):
                self.routes.append(("STATIC", prefix, path))

        class _FakeApp:
            def __init__(self, middlewares=None):
                self.router = _FakeRouter()
                self.on_startup = []
                self.on_cleanup = []
                self.middlewares = list(middlewares or [])

        web_mod.Application = _FakeApp
        web_mod.middleware = lambda fn: fn
        web_mod.run_app = lambda *a, **kw: None
        web_mod.Request = object

        aiohttp_mod.web = web_mod
        aiohttp_mod.ClientSession = object
        aiohttp_mod.ClientTimeout = lambda **kw: types.SimpleNamespace(**kw)
        aiohttp_mod.ClientError = type("ClientError", (Exception,), {})
        aiohttp_mod.ClientPayloadError = type("ClientPayloadError", (Exception,), {})
        aiohttp_mod.TCPConnector = object
        _ensure_stub("aiohttp", aiohttp_mod)
        _ensure_stub("aiohttp.web", web_mod)

    if _is_missing("telethon"):
        telethon_mod = types.ModuleType("telethon")
        telethon_mod.TelegramClient = object
        telethon_mod.events = types.SimpleNamespace(NewMessage=object, CallbackQuery=object)
        telethon_mod.Button = types.SimpleNamespace(inline=lambda *a, **kw: None)
        telethon_mod.helpers = types.SimpleNamespace(generate_random_long=lambda: 123456)

        sessions_mod = types.ModuleType("telethon.sessions")
        sessions_mod.StringSession = object

        network_mod = types.ModuleType("telethon.network")
        network_mod.MTProtoSender = object

        tl_mod = types.ModuleType("telethon.tl")
        alltl_mod = types.ModuleType("telethon.tl.alltlobjects")
        alltl_mod.LAYER = 1

        funcs_mod = types.ModuleType("telethon.tl.functions")
        funcs_mod.InvokeWithLayerRequest = object

        auth_mod = types.ModuleType("telethon.tl.functions.auth")
        auth_mod.ExportAuthorizationRequest = object
        auth_mod.ImportAuthorizationRequest = object

        upload_mod = types.ModuleType("telethon.tl.functions.upload")
        upload_mod.SaveFilePartRequest = object
        upload_mod.SaveBigFilePartRequest = object

        messages_mod = types.ModuleType("telethon.tl.functions.messages")
        messages_mod.CreateForumTopicRequest = object
        messages_mod.ForwardMessagesRequest = object

        types_mod = types.ModuleType("telethon.tl.types")
        for attr in (
            "DocumentAttributeVideo",
            "DocumentAttributeFilename",
            "InputFile",
            "InputFileBig",
            "TypeInputFile",
            "MessageActionTopicCreate",
        ):
            setattr(types_mod, attr, type(attr, (), {"__init__": lambda self, *a, **kw: None}))

        _ensure_stub("telethon", telethon_mod)
        _ensure_stub("telethon.sessions", sessions_mod)
        _ensure_stub("telethon.network", network_mod)
        _ensure_stub("telethon.tl", tl_mod)
        _ensure_stub("telethon.tl.alltlobjects", alltl_mod)
        _ensure_stub("telethon.tl.functions", funcs_mod)
        _ensure_stub("telethon.tl.functions.auth", auth_mod)
        _ensure_stub("telethon.tl.functions.upload", upload_mod)
        _ensure_stub("telethon.tl.functions.messages", messages_mod)
        _ensure_stub("telethon.tl.types", types_mod)


class FakeRequest:
    def __init__(
        self,
        payload=None,
        path="/upload",
        headers=None,
        cookies=None,
        query=None,
        method="GET",
        remote="127.0.0.1",
    ):
        self._payload = payload if payload is not None else {}
        self.path = path
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.query = query or {}
        self.method = method
        self.remote = remote

    async def json(self):
        return self._payload


def load_isolated_main():
    """Importiert vod-uploader/main.py mit Temp-Verzeichnissen und Fake-Secrets."""
    install_dependency_stubs()
    tmpdir = tempfile.TemporaryDirectory(prefix="vod_test_isolated_")
    base = tmpdir.name
    env_overrides = {
        "TELEGRAM_API_ID": "12345",
        "TELEGRAM_API_HASH": "test-hash-not-real",
        "TELEGRAM_BOT_TOKEN": "000000:TEST-TOKEN-NOT-REAL",
        "TELEGRAM_CHAT_ID": "-1001111111111",
        "TELEGRAM_FORUM_CHAT_ID": "-1002222222222",
        "STATE_DIR": os.path.join(base, "state"),
        "RSS_STATE_FILE": os.path.join(base, "rss", "rss_state.json"),
        "TOPICS_CACHE_FILE": os.path.join(base, "topics", "topics_cache.json"),
        "BOT_SESSION_FILE": os.path.join(base, "session", "vod_bot_session"),
        "RSS_ENABLED": "false",
        "RSS_OPML_FILE": "",
        "RSS_FEED_URLS": "",
        "INTERNAL_API_TOKEN": "",
        "NOTUBE_COOKIES_FILE": os.path.join(base, "nonexistent_cookies.txt"),
    }
    sys.modules.pop("main", None)
    with mock.patch.dict(os.environ, env_overrides, clear=False):
        main_mod = importlib.import_module("main")
    # Auch dotenv.load_dotenv darf spaeter keine echte .env ziehen;
    # die Pfade zeigen dauerhaft in tmpdir.
    return main_mod, tmpdir
