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
        "id": "uploads",
        "title": "Uploads & Limits",
        "description": "Steuert Parallelität, Split-Grenzen und Download-Timeouts im laufenden Betrieb.",
    },
    {
        "id": "disk_guard",
        "title": "Disk-Guard (Speicherschutz)",
        "description": "Prüft vor jedem Download und Split, ob genug freier Speicherplatz vorhanden ist.",
    },
    {
        "id": "dedup",
        "title": "Cross-Source-Duplikate",
        "description": "Erkennt identische Streams zwischen Streamrecorder und RSS (Streamer/Topic, Datum, Dauer).",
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
        "key": "rss_max_items_per_poll",
        "section": "rss",
        "type": "int",
        "label": "Max. neue Items pro Poll",
        "description": "0 = unbegrenzt. Begrenzt, wie viele neue Videos pro RSS-Durchlauf verarbeitet werden.",
        "default": 10,
        "min": 0,
        "max": 100,
    },
    {
        "key": "rss_retry_base_seconds",
        "section": "rss",
        "type": "int",
        "label": "Retry-Backoff Basis (Sekunden)",
        "description": "Wartezeit vor dem ersten Wiederholungsversuch nach einem RSS-Fehler.",
        "default": 900,
        "min": 60,
        "max": 86400,
    },
    {
        "key": "rss_retry_max_delay_seconds",
        "section": "rss",
        "type": "int",
        "label": "Retry-Backoff Maximum (Sekunden)",
        "description": "Maximale Wartezeit zwischen zwei automatischen RSS-Retries.",
        "default": 21600,
        "min": 60,
        "max": 604800,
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
        "key": "streamrecorder_enabled",
        "section": "streamrecorder",
        "type": "bool",
        "label": "Streamrecorder-Poller aktiv",
        "description": "Startet oder stoppt den nativen Streamrecorder-Poller sofort ohne Neustart.",
        "default": False,
    },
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
    # --- Uploads & Limits ---
    {
        "key": "parallel_upload_workers",
        "section": "uploads",
        "type": "int",
        "label": "Parallele Upload-Worker",
        "description": "Anzahl gleichzeitiger MTProto-Verbindungen beim Telegram-Upload (1–8).",
        "default": 3,
        "min": 1,
        "max": 8,
    },
    {
        "key": "download_inactivity_timeout",
        "section": "uploads",
        "type": "int",
        "label": "Download-Inaktivitäts-Timeout (Sekunden)",
        "description": "Abbruch, wenn so lange keine Bytes beim direkten Download eintreffen.",
        "default": 120,
        "min": 15,
        "max": 1800,
    },
    {
        "key": "upload_split_threshold_gb",
        "section": "uploads",
        "type": "str",
        "label": "Split-Schwelle Override (GiB)",
        "description": "Leer = automatisch (3.7 GiB Premium / 1.8 GiB Bot). Beispiel: 3.5 oder 1.7.",
        "placeholder": "automatisch",
        "default": "",
        "max_length": 16,
        "optional_positive_float": True,
        "max_float": 4.0,
    },
    {
        "key": "upload_target_part_gb",
        "section": "uploads",
        "type": "str",
        "label": "Zielgröße pro Teil Override (GiB)",
        "description": "Leer = automatisch (3.2 GiB Premium / 1.4 GiB Bot). Beispiel: 3.0 oder 1.4.",
        "placeholder": "automatisch",
        "default": "",
        "max_length": 16,
        "optional_positive_float": True,
        "max_float": 4.0,
    },
    # --- Disk-Guard ---
    {
        "key": "disk_min_free_gb",
        "section": "disk_guard",
        "type": "int",
        "label": "Mindest-Puffer (GiB)",
        "description": "So viel Speicherplatz muss nach Download/Split mindestens frei bleiben (0 = nur Faktor).",
        "default": 5,
        "min": 0,
        "max": 500,
    },
    {
        "key": "disk_size_factor",
        "section": "disk_guard",
        "type": "select",
        "label": "Platzfaktor auf erwartete Größe",
        "description": "Multiplikator vor Download (für Split wird automatisch 0.5 abgezogen, mind. 1.0x).",
        "default": "2.0",
        "options": [
            {"value": "1.0", "label": "1.0× (knapp)"},
            {"value": "1.5", "label": "1.5× (moderat)"},
            {"value": "2.0", "label": "2.0× (empfohlen)"},
            {"value": "2.5", "label": "2.5× (konservativ)"},
            {"value": "3.0", "label": "3.0× (sehr sicher)"},
        ],
    },
    # --- Cross-Source-Dedup (#14) ---
    {
        "key": "cross_source_dedup_mode",
        "section": "dedup",
        "type": "select",
        "label": "Modus",
        "description": "Verhalten bei erkanntem Cross-Source-Duplikat zwischen Streamrecorder und RSS.",
        "default": "warn",
        "options": [
            {"value": "off", "label": "Aus"},
            {"value": "warn", "label": "Nur warnen (trotzdem hochladen)"},
            {"value": "skip", "label": "Automatisch überspringen"},
        ],
    },
    {
        "key": "cross_source_dedup_window_hours",
        "section": "dedup",
        "type": "int",
        "label": "Zeitfenster (Stunden)",
        "description": "Maximaler Abstand zwischen Aufnahme- und Veröffentlichungsdatum (1–168h).",
        "default": 24,
        "min": 1,
        "max": 168,
    },
    {
        "key": "cross_source_dedup_duration_tolerance_sec",
        "section": "dedup",
        "type": "int",
        "label": "Dauer-Toleranz (Sekunden)",
        "description": "Erlaubte Abweichung der Videodauer (zusätzlich zu 5% relativer Toleranz).",
        "default": 180,
        "min": 30,
        "max": 1800,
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
        if spec.get("optional_positive_float") and value:
            try:
                num = float(value.replace(",", "."))
            except ValueError as exc:
                raise ValueError(f"Zahl (z. B. 1.8) oder leer erwartet für '{key}'.") from exc
            max_f = spec.get("max_float")
            if num <= 0 or (max_f is not None and num > float(max_f)):
                limit_hint = f" (max. {max_f})" if max_f is not None else ""
                raise ValueError(f"Wert für '{key}' muss > 0{limit_hint} sein.")
            return str(round(num, 2))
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
