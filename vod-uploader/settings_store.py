"""Schema-basierter, persistenter Laufzeit-Einstellungs-Store.

Neue Einstellungen koennen zentral in ``SETTINGS_SCHEMA`` (und optional
``SETTINGS_SECTIONS``) ergaenzt werden. Validierung, Persistenz (SQLite
``kv_meta`` oder ``settings.json``), API-Antwort und die Einstellungsseite im
Dashboard werden automatisch daraus erzeugt.

Hinweis: Keine Geheimnisse (Tokens, API-Keys, Session-Strings) hier speichern.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Any

logger = logging.getLogger("vod_uploader.settings")

META_KEY = "app_settings"

SETTINGS_SECTIONS: list[dict[str, str]] = [
    {
        "id": "topic_index",
        "title": "Angepinnte Topic-Übersicht",
        "description": "Pflegt pro Forum-Topic eine angepinnte Nachricht mit Links zu den letzten archivierten VODs.",
    },
    {
        "id": "digest",
        "title": "Telegram-Digest",
        "description": "Optionaler kompakter Tages- oder Wochenbericht per Telegram (VODs, Größe, Fehler, Speicher, Cookies).",
    },
    {
        "id": "rss",
        "title": "RSS-Poller & Schutzlimits",
        "description": "Steuert den RSS-Poller und harte Timeouts gegen hängende Jobs.",
    },
    {
        "id": "streamrecorder",
        "title": "Streamrecorder-Poller",
        "description": "Laufzeit-Optionen für den nativen Streamrecorder-Poller.",
    },
    {
        "id": "general",
        "title": "Allgemein & Alerts",
        "description": "Benachrichtigungs-Cooldown und Weiterleitungsoptionen.",
    },
]

WEEKDAY_OPTIONS = [
    {"value": "0", "label": "Montag"},
    {"value": "1", "label": "Dienstag"},
    {"value": "2", "label": "Mittwoch"},
    {"value": "3", "label": "Donnerstag"},
    {"value": "4", "label": "Freitag"},
    {"value": "5", "label": "Samstag"},
    {"value": "6", "label": "Sonntag"},
]

SETTINGS_SCHEMA: list[dict[str, Any]] = [
    # --- Topic-Index ---
    {
        "key": "topic_index_enabled",
        "section": "topic_index",
        "type": "bool",
        "label": "Angepinnte Übersicht aktivieren",
        "description": "Aktualisiert die angepinnte VOD-Liste nach jedem neuen Forum-Upload. Der Bot benötigt das Recht „Nachrichten anheften“.",
        "default": False,
    },
    {
        "key": "topic_index_limit",
        "section": "topic_index",
        "type": "int",
        "label": "Links pro Topic (N)",
        "description": "Wie viele der neuesten VODs in der angepinnten Nachricht verlinkt werden (1–50).",
        "default": 15,
        "min": 1,
        "max": 50,
    },
    # --- Digest ---
    {
        "key": "digest_enabled",
        "section": "digest",
        "type": "bool",
        "label": "Geplanten Digest aktivieren",
        "description": "Startet oder stoppt den Hintergrund-Zeitplan sofort ohne Neustart.",
        "default": False,
    },
    {
        "key": "digest_interval",
        "section": "digest",
        "type": "select",
        "label": "Intervall",
        "description": "Zeitraum und Versand-Rhythmus des Berichts.",
        "default": "daily",
        "options": [
            {"value": "daily", "label": "Täglich (letzte 24h)"},
            {"value": "weekly", "label": "Wöchentlich (letzte 7 Tage)"},
        ],
    },
    {
        "key": "digest_hour_utc",
        "section": "digest",
        "type": "int",
        "label": "Sendezeit (Stunde UTC)",
        "description": "Stunde in UTC (0–23), z. B. 8 für 08:00 UTC.",
        "default": 8,
        "min": 0,
        "max": 23,
    },
    {
        "key": "digest_weekday",
        "section": "digest",
        "type": "select",
        "label": "Wochentag (nur wöchentlich)",
        "description": "An welchem Tag der Wochen-Digest versendet wird.",
        "default": "0",
        "options": WEEKDAY_OPTIONS,
    },
    {
        "key": "digest_chat_id",
        "section": "digest",
        "type": "str",
        "label": "Empfänger Chat-ID(s) / @Usernames",
        "description": "Kommagetrennt. Leer lassen, um ALERT_CHAT_ID bzw. ALLOWED_DASHBOARD_USERS als Fallback zu nutzen.",
        "placeholder": "z. B. -1001234567890, @MeinUser",
        "default": "",
        "max_length": 400,
    },
    # --- RSS ---
    {
        "key": "rss_enabled",
        "section": "rss",
        "type": "bool",
        "label": "RSS-Poller aktiv",
        "description": "Schaltet den RSS-Poller dauerhaft ein oder aus (synchron mit dem Button im Dashboard). Beim Ausschalten werden hängende RSS-Jobs abgebrochen.",
        "default": True,
    },
    {
        "key": "rss_poll_interval_seconds",
        "section": "rss",
        "type": "int",
        "label": "Poll-Intervall (Sekunden)",
        "description": "Abstand zwischen automatischen RSS-Abfragen (mind. 60s).",
        "default": 900,
        "min": 60,
        "max": 86400,
    },
    {
        "key": "rss_item_timeout_seconds",
        "section": "rss",
        "type": "int",
        "label": "Item-Timeout (Sekunden)",
        "description": "Hartes Zeitlimit für ein einzelnes RSS-Video (Standard: 5400 = 90 Min.).",
        "default": 5400,
        "min": 60,
        "max": 21600,
    },
    {
        "key": "rss_probe_timeout_seconds",
        "section": "rss",
        "type": "int",
        "label": "Probe-Timeout (Sekunden)",
        "description": "Zeitlimit für die Vorabprüfung eines Videos.",
        "default": 180,
        "min": 15,
        "max": 1800,
    },
    {
        "key": "rss_poll_timeout_seconds",
        "section": "rss",
        "type": "int",
        "label": "Feed-Poll-Timeout (Sekunden)",
        "description": "Zeitlimit für das Abrufen der RSS-Feeds pro Lauf.",
        "default": 300,
        "min": 30,
        "max": 1800,
    },
    {
        "key": "rss_max_retries_per_poll",
        "section": "rss",
        "type": "int",
        "label": "Max. Retries pro Poll",
        "description": "0 = unbegrenzt. Begrenzt, wie viele alte Retry-Items pro Lauf vorgezogen werden.",
        "default": 3,
        "min": 0,
        "max": 50,
    },
    # --- Streamrecorder ---
    {
        "key": "streamrecorder_shadow_mode",
        "section": "streamrecorder",
        "type": "bool",
        "label": "Shadow-Mode",
        "description": "Wenn aktiv, loggt der native Streamrecorder-Poller gefundene Videos nur, ohne sie einzureihen.",
        "default": True,
    },
    {
        "key": "streamrecorder_poll_interval_seconds",
        "section": "streamrecorder",
        "type": "int",
        "label": "Poll-Intervall (Sekunden)",
        "description": "Abstand zwischen Streamrecorder-Abfragen (mind. 60s).",
        "default": 900,
        "min": 60,
        "max": 86400,
    },
    # --- Allgemein ---
    {
        "key": "alert_cooldown_seconds",
        "section": "general",
        "type": "int",
        "label": "Alert-Cooldown (Sekunden)",
        "description": "Mindestabstand zwischen zwei identischen Cookie-/Fehler-Warnungen per Telegram.",
        "default": 21600,
        "min": 60,
        "max": 604800,
    },
    {
        "key": "forward_drop_author",
        "section": "general",
        "type": "bool",
        "label": "Weiterleiten ohne Absender-Header",
        "description": "Entfernt beim Weiterleiten ins Forum den „Weitergeleitet von“-Hinweis (drop_author).",
        "default": True,
    },
]

_SCHEMA_BY_KEY: dict[str, dict[str, Any]] = {entry["key"]: entry for entry in SETTINGS_SCHEMA}


def validate_setting_value(spec: dict[str, Any], raw: Any) -> Any:
    """Validiert und normalisiert einen einzelnen Einstellungswert anhand des Schemas."""
    key = spec["key"]
    kind = spec["type"]

    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        text = str(raw if raw is not None else "").strip().lower()
        if text in ("true", "1", "yes", "on"):
            return True
        if text in ("false", "0", "no", "off"):
            return False
        raise ValueError(f"Ungültiger Wahrheitswert für '{key}'.")

    if kind == "int":
        if isinstance(raw, bool):
            raise ValueError(f"Ganzzahl erwartet für '{key}'.")
        try:
            value = int(str(raw).strip())
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Ganzzahl erwartet für '{key}'.") from exc
        min_v = spec.get("min")
        max_v = spec.get("max")
        if min_v is not None and value < min_v:
            raise ValueError(f"Wert für '{key}' muss >= {min_v} sein.")
        if max_v is not None and value > max_v:
            raise ValueError(f"Wert für '{key}' muss <= {max_v} sein.")
        return value

    if kind == "select":
        value = str(raw if raw is not None else "").strip()
        allowed = {str(opt["value"]) for opt in spec.get("options") or []}
        if value not in allowed:
            raise ValueError(f"Ungültige Auswahl '{value}' für '{key}'.")
        return value

    if kind == "str":
        value = str(raw if raw is not None else "").strip()
        max_len = int(spec.get("max_length") or 500)
        if len(value) > max_len:
            raise ValueError(f"Wert für '{key}' ist zu lang (max. {max_len} Zeichen).")
        return value

    raise ValueError(f"Unbekannter Einstellungstyp '{kind}' für '{key}'.")


class SettingsStore:
    """Persistiert Laufzeit-Overrides ueber .env-Defaults in SQLite oder JSON."""

    def __init__(
        self,
        state_dir: str,
        *,
        db: Any = None,
        defaults: dict[str, Any] | None = None,
    ) -> None:
        self.state_dir = state_dir
        self.file_path = os.path.join(state_dir, "settings.json")
        self.db = db
        self._io_lock = threading.RLock()
        self._defaults: dict[str, Any] = {}
        for spec in SETTINGS_SCHEMA:
            k = spec["key"]
            raw_default = defaults[k] if defaults and k in defaults else spec.get("default")
            try:
                self._defaults[k] = validate_setting_value(spec, raw_default)
            except ValueError:
                self._defaults[k] = validate_setting_value(spec, spec.get("default"))
        self._overrides: dict[str, Any] = self._load_overrides()

    def _load_overrides(self) -> dict[str, Any]:
        raw_data: Any = None
        if self.db is not None and hasattr(self.db, "get_meta"):
            try:
                raw_text = self.db.get_meta(META_KEY)
                if raw_text:
                    raw_data = json.loads(raw_text)
            except Exception as exc:
                logger.warning("Konnte Einstellungen aus SQLite nicht lesen: %s", exc)
        elif os.path.exists(self.file_path):
            try:
                with open(self.file_path, "r", encoding="utf-8") as fh:
                    raw_data = json.load(fh)
            except (OSError, json.JSONDecodeError) as exc:
                logger.warning("Konnte Einstellungen aus %s nicht lesen: %s", self.file_path, exc)

        if not isinstance(raw_data, dict):
            return {}

        cleaned: dict[str, Any] = {}
        for key, value in raw_data.items():
            spec = _SCHEMA_BY_KEY.get(key)
            if not spec:
                continue
            try:
                cleaned[key] = validate_setting_value(spec, value)
            except ValueError:
                continue
        return cleaned

    def _save_overrides(self) -> None:
        payload = json.dumps(self._overrides, ensure_ascii=False, indent=2)
        if self.db is not None and hasattr(self.db, "set_meta"):
            try:
                self.db.set_meta(META_KEY, payload)
                return
            except Exception as exc:
                logger.warning("Konnte Einstellungen nicht in SQLite speichern: %s", exc)
        with self._io_lock:
            parent = os.path.dirname(self.file_path)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self.file_path}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_path, self.file_path)

    def get(self, key: str) -> Any:
        if key in self._overrides:
            return self._overrides[key]
        return self._defaults.get(key)

    def values(self) -> dict[str, Any]:
        return {spec["key"]: self.get(spec["key"]) for spec in SETTINGS_SCHEMA}

    def update(self, patch: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
        """Validiert und speichert Teil-Updates. Gibt (neue_werte, geaenderte_keys) zurueck."""
        if not isinstance(patch, dict):
            raise ValueError("JSON-Objekt erwartet.")
        validated: dict[str, Any] = {}
        for key, raw in patch.items():
            spec = _SCHEMA_BY_KEY.get(key)
            if not spec:
                raise ValueError(f"Unbekannte Einstellung: '{key}'.")
            validated[key] = validate_setting_value(spec, raw)

        changed: list[str] = []
        with self._io_lock:
            for key, value in validated.items():
                old_effective = self.get(key)
                if value == self._defaults.get(key):
                    self._overrides.pop(key, None)
                else:
                    self._overrides[key] = value
                if value != old_effective:
                    changed.append(key)
            self._save_overrides()
        return self.values(), changed

    def reset_all(self) -> dict[str, Any]:
        with self._io_lock:
            self._overrides = {}
            self._save_overrides()
        return self.values()

    def set_silent(self, key: str, value: Any) -> None:
        """Synchronisiert einen Einzelwert (z. B. vom Dashboard-RSS-Toggle) still in den Store."""
        spec = _SCHEMA_BY_KEY.get(key)
        if not spec:
            return
        try:
            validated = validate_setting_value(spec, value)
        except ValueError:
            return
        with self._io_lock:
            if validated == self._defaults.get(key):
                self._overrides.pop(key, None)
            else:
                self._overrides[key] = validated
            self._save_overrides()

    def api_payload(self, live_overrides: dict[str, Any] | None = None) -> dict[str, Any]:
        """Erzeugt Schema + aktuelle Werte + Override-Status fuer die Einstellungsseite."""
        items: list[dict[str, Any]] = []
        values_out: dict[str, Any] = {}
        for spec in SETTINGS_SCHEMA:
            key = spec["key"]
            if live_overrides and key in live_overrides:
                current = live_overrides[key]
            else:
                current = self.get(key)
            values_out[key] = current
            items.append({
                **spec,
                "default": self._defaults.get(key),
                "value": current,
                "overridden": key in self._overrides,
            })
        return {
            "sections": SETTINGS_SECTIONS,
            "settings": items,
            "values": values_out,
            "backend": "sqlite" if self.db is not None else "json",
        }
