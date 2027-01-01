# Streamrecorder VOD Uploader

Automatisiertes Video-Archiv: **n8n** liest neue Streamrecorder-Recordings aus und
uebergibt sie an einen **Telegram-Bot**, der sie herunterlaedt, bei Bedarf
aufteilt und in Telegram-Foren ablegt. Zusaetzlich archiviert der Bot Videos aus
**rss.app-Feeds** per `notube.cc`.

> Inoffizielles Privatprojekt. Keine Verbindung zu Streamrecorder, Telegram,
> n8n, rss.app oder notube.cc. Nutzung auf eigene Verantwortung.

## Inhalt

- [Features](#features)
- [Architektur](#architektur)
- [Voraussetzungen](#voraussetzungen)
- [Schnellstart](#schnellstart)
- [Konfiguration](#konfiguration)
- [HTTP-Endpunkte](#http-endpunkte)
- [Dashboard](#dashboard)
- [n8n-Integration](#n8n-integration)
- [Persistenter Job-State](#persistenter-job-state)
- [Betrieb](#betrieb)
- [Sicherheit](#sicherheit)
- [Rechtliches & Lizenzstatus](#rechtliches--lizenzstatus)
- [Projektstruktur](#projektstruktur)
- [Fehlersuche](#fehlersuche)
## Features

- **Streamrecorder-Uploads** per n8n oder eingebautem `streamrecorder_poller`: Download,
  optionales 1,8-GB-/3,7-GB-Splitting (Bot bzw. Telegram-Premium-User-Session),
  Telegram-Upload, Weiterleitung in Forum-Topics, Markierung als `downloaded`.
- **Dynamische Zielkanäle**: Streamrecorder-Targets werden live aus dem Account gelesen.
- **RSS-Archiv**: rss.app-Feeds (YouTube, TikTok, X, Instagram, ...) werden per
  `notube.cc` aufgeloest und durch dieselbe Pipeline geschickt.
- **Dashboard** (`/voduploader`) mit Telegram-Login, Queue, aktivem Upload, Historie,
  Logs, RSS-Status, Cookie-Verwaltung, Topic-Verwaltung (`/voduploader/topics`),
  Archiv-Pflege (`/voduploader/archive`), Live-Einstellungen (`/voduploader/settings`)
  und Buttons zum Starten der n8n-Workflows.
- **Öffentliche VOD-Suche (`topic-search`)**: Read-only-Webapp mit SQLite-FTS5-Volltextsuche,
  Suchoperatoren, Streamer-Profilen, Mehrfachauswahl, Filter-RSS und CSV/JSON-Export.
- **Persistenter SQLite-State (`state.db`)**: Neustarts/Deploys verlieren weder Jobs noch
  Dashboard-Sessions; bereits hochgeladene Teile werden nach einem Abbruch übersprungen.
- **Idempotenz & Cross-Source-Dedup**: Doppelte `/upload`-Requests erzeugen keine doppelten
  Telegram-Nachrichten; Duplikate zwischen Streamrecorder und RSS werden erkannt.

## Architektur

```
                    ┌──────────────────────────────┐
  Streamrecorder ──▶│  n8n (extern, nicht im Repo) │
       API          │  3 Workflows, 15-Min-Takt    │
                    └──────────────┬───────────────┘
                                   │ POST /upload (JSON)
                                   ▼
  rss.app ──▶ rss_archiver ──▶ ┌─────────────────────────────┐
                               │  vod_uploader (Container)   │
  Dashboard ◀── /voduploader ──│  aiohttp + Telethon         │
                               │  Queue / job_store          │
                               └───────┬─────────────┬───────┘
                                       │             │
                             ./state_data       Telegram API
                          (Jobs + Dateien)   (Chat + Forum-Topics)
```

- **n8n** ermittelt neue Recordings und schickt einen Job pro Datei.
- **vod_uploader** serialisiert alle Uploads, laedt herunter, splittet > 1,8 GB,
  laedt nach Telegram hoch und leitet in das passende Forum-Topic weiter.
- **state_data** haelt Queue und Fortschritt auf einem Volume fest.

## Voraussetzungen

- Docker mit Compose v2
- Telegram: `api_id`/`api_hash` von <https://my.telegram.org>, Bot-Token von
  [@BotFather](https://t.me/BotFather), Ziel-Chat und Forum-ID
- Streamrecorder-Account (Session-Cookie) fuer die Recording-Uploads
- Optional: n8n-Instanz fuer die Automatisierung
- Optional: rss.app-Feeds fuer das RSS-Archiv

## Schnellstart

```bash
git clone https://github.com/protocatzk/streamrecorder-n8n-vod-uploader.git
cd streamrecorder-n8n-vod-uploader/vod-uploader

cp .env.example .env
# .env ausfuellen: Telegram-Zugangsdaten, Chat-IDs, RSS/n8n optional

docker compose build
docker compose up -d
docker compose logs -f vod_uploader
```

Danach:

- Dashboard: `http://<host>:8080/voduploader` (Login per Telegram-Deep-Link)
- Health: `http://<host>:8080/health`

Im Beispiel-Compose laeuft der Container hinter Traefik; ohne Traefik muss ein
Port veroeffentlicht werden (z. B. `ports: ["8080:8080"]`) und die
`traefik.*`-Labels muessen entfernt werden.

## Konfiguration

Alle Einstellungen liegen in `vod-uploader/.env` (Vorlage:
`.env.example`). Die vollstaendige Liste inklusive RSS-Optionen steht in
[`vod-uploader/README.md`](vod-uploader/README.md).

Die wichtigsten Variablen:

| Variable | Bedeutung |
|---|---|
| `TELEGRAM_API_ID` / `TELEGRAM_API_HASH` | Telegram-API-Zugang (my.telegram.org) |
| `TELEGRAM_BOT_TOKEN` | Bot-Token |
| `TELEGRAM_CHAT_ID` | Ziel-Chat fuer Uploads |
| `TELEGRAM_FORUM_CHAT_ID` | Forum-Supergruppe fuer Topic-Weiterleitung |
| `ALLOWED_DASHBOARD_USERS` | Telegram-Handles/IDs fuer den Dashboard-Login |
| `PARALLEL_UPLOAD_WORKERS` | Parallele Upload-Verbindungen (Default 3) |
| `DOWNLOAD_INACTIVITY_TIMEOUT` | Abbruch bei Inaktivitaet in Sekunden |
| `RSS_ENABLED` / `RSS_FEED_URLS` | RSS-Archiv und Feeds |
| `RSS_ARCHIVE_CHAT_ID` / `RSS_ARCHIVE_FORUM_CHAT_ID` | Ziele fuer RSS-Uploads |
| `NOTUBE_COOKIES_FILE` | notube-Cookies (Default `/app/ytdlp/notube_cookies.txt`) |
| `NOTUBE_FORMAT` | `auto` (Plus: `mp42k`, sonst `mp4hd`) |
| `N8N_WEBHOOKS` | Webhook-URLs fuer die Dashboard-Buttons (`name=url,...`) |
| `STATE_DIR` | Pfad des Job-Spools (Default `/app/state`) |
| `JOB_DONE_TTL_DAYS` | Duplikat-Gedaechtnis in Tagen (Default 14) |
| `JOB_STALE_DAYS` | Aufraeumen verwaister Job-Verzeichnisse (Default 3) |

> `.env`, Session-Dateien, Cookies und `state_data/` sind per `.gitignore`
> ausgeschlossen und gehoeren **nicht** ins Repository.

## HTTP-Endpunkte

| Methode | Pfad | Zweck |
|---|---|---|
| `POST` | `/upload` | Job von n8n; antwortet `202 duplicate` bei bereits laufendem/erledigtem Job |
| `GET` | `/health` | Status, Queue-Laenge, RSS-Zusammenfassung |
| `POST` | `/rss/check` | RSS-Poll manuell ausloesen (`202` gestartet, `409` laeuft) |
| `POST` | `/rss/backfill?limit=10` | Die neuesten N bestehenden Videos nacharchivieren |
| `GET` | `/rss/status` | Feed-Status, Zaehler, Fehler |
| `POST` | `/n8n/run?name=<key>` | n8n-Workflow per Webhook starten (Dashboard-Session noetig) |
| `POST` | `/voduploader/api/jobs/cancel` | Wartenden/laufenden Job abbrechen (`{"key": "..."}`) |
| `GET` | `/voduploader` | Dashboard |
| `GET` | `/voduploader/topics` | Topic-Verwaltung |
| `GET` | `/voduploader/archive` | Archiv-Pflege (Duplikat-Scanner & Unmapped-Mapper) |
| `GET` | `/voduploader/settings` | Schema-basierte Laufzeit-Einstellungen |
| `GET` | `/cookies/streamrecorder` | Streamrecorder-Cookie für n8n (`INTERNAL_API_TOKEN` zwingend) |

Unter dem Traefik-Prefix existieren dieselben Endpunkte zusaetzlich als
`/voduploader/...` (das Dashboard nutzt diese Variante).

## Dashboard

- **Login** per Telegram: Das Dashboard erzeugt einen Deep-Link, die Anmeldung
  wird im Bot per Inline-Button bestaetigt. Nur `ALLOWED_DASHBOARD_USERS` haben
  Zugriff.
- **Aktiver Upload / Queue / Historie / Logs** werden per Server-Sent-Events
  live aktualisiert.
- **Jobs abbrechen**: Der aktive Job und jeder Queue-Eintrag haben einen
  Abbrechen-Button. Bereits gesendete Telegram-Teile werden geloescht, der Job
  wird nicht fortgesetzt (siehe `vod-uploader/README.md`).
- **RSS-Archiv**: Feed-Status, Zaehler und Buttons *Jetzt pruefen* /
  *10 nachholen*.
- **n8n-Workflows**: Karten mit einem Button pro Account; sichtbar, sobald
  `N8N_WEBHOOKS` konfiguriert ist.
- **Topics verwalten**: Aliase und Forum-Topic-IDs pflegen
  (`topics_cache.json`).

## n8n-Integration

Die Workflows liegen **nicht** in diesem Repository, sondern in der n8n-Instanz
(Backups separat aufbewahren). Sie bestehen pro Streamrecorder-Account aus:

1. **Schedule Trigger** (z. B. alle 15 Minuten) und optional einem
   **Webhook Trigger** fuer den Dashboard-Button.
2. **Configuration**: Session-Cookie des Accounts.
3. **Get Streamrecorder Targets**: liest `https://streamrecorder.io/userrecordings`
   und extrahiert die abonnierten TargetIDs inklusive Name und Plattform.
   (Die JSON-API `recordingsv2` kann das nicht – sie verlangt eine `targetid`.)
4. **Loop Streamers** → **Get Recordings** (`/api/user/recordingsv2`) →
   Filter auf `status=finished`, `downloaded=false` →
   **Upload to Telegram** (`POST http://vod_uploader:8080/upload`).

Dadurch werden neu abonnierte Kanaele automatisch mitgenommen, ohne die
Workflow-Datei anzupassen. Der Bot ist im selben Docker-Netz wie n8n
(`n8n_n8n-network`), damit `http://vod_uploader:8080` und
`http://n8n:5678/webhook/...` erreichbar sind.

## Öffentliche VOD-Suche

Im Tab **VODs** lassen sich mehrere Streamer und Plattformen auswählen. Innerhalb
einer Gruppe genügt ein Treffer. Die Zahl neben jeder Option berücksichtigt die
übrigen Filter und den Suchtext. Bei null Treffern zeigt die Suche, welche Filter
sich entfernen lassen und wie viele VODs dadurch sichtbar werden.

Findet die normale Suche nichts, prüft sie Streamer-Namen und Aliase auf Tippfehler.
Ab vier Zeichen ist eine Änderung erlaubt, ab acht Zeichen sind es bis zu zwei.
Die Suche kennzeichnet ähnliche Treffer. Phrasen in Anführungszeichen, numerische
IDs und Suchoperatoren wie `streamer:Alice` bleiben exakt.

Unter **Streamer → Profil** öffnet sich das Archiv eines Streamers. Ein Klick auf
einen aktiven Kalendertag filtert nach Aufnahmedatum. Derselbe Klick hebt den
Tagesfilter wieder auf. **Profil-RSS** enthält das ganze Profil, **RSS** in der
Ergebnisleiste berücksichtigt zusätzlich die aktuellen Filter.

- `?profile=topic:123` öffnet das Profil des Telegram-Topics 123 (inkl. Merken,
  Link kopieren und klickbarem Plattform-Filter).
- `?streamer=topic:123,topic:456,user:alice` kombiniert zwei Topics und den
  Streamer mit dem Schlüssel `alice` ohne Topic. Ältere Namensfilter bleiben gültig.
- `?exclude_platform=tiktok` oder `-platform:tiktok` schließt einzelne Plattformen aus.
- Ansicht, Seitengröße, Sortierung, eingeklappte Filtergruppen und der Gesehen-Status
  werden lokal im Browser gespeichert. Über **Merkliste → Backup ↓ / Import ↑** lassen
  sich Favoriten, Verlauf und Einstellungen als JSON sichern und übertragen.
- Das Uhrsymbol öffnet die letzten zehn Suchbegriffe. Dort lassen sich einzelne
  Einträge oder der gesamte Verlauf löschen. Abschalten löscht auch bestehende Einträge.

Die Interaktionstests laufen mit Node.js 22 und jsdom im Projektverzeichnis.
Die Testabhängigkeiten bleiben außerhalb des Projekts.

```bash
test_dir=$(mktemp -d)
npm install --prefix "$test_dir" --ignore-scripts --no-audit --no-fund jsdom@26.1.0
NODE_PATH="$test_dir/node_modules" node --test tests/topic_search_ui.cjs
```

## Persistenter Job-State

Das Volume `./state_data` (im Container `/app/state`) enthaelt:

| Datei/Ordner | Inhalt |
|---|---|
| `state.db` | gemeinsame SQLite-Datenbank (Jobs, Done-Log, VOD-Suchindex inkl. FTS5, RSS-State, Sessions, Topics, Duplikat-Paare) |
| `jobs/<key>/` | Download-Datei, Thumbnail und Split-Teile |

`topic-search` mountet `./state_data` read-only (`:ro`) und liest direkt aus `state.db`
(mit leichtgewichtigem `search_rev`-Check, sodass Sessions/RSS-Writes keinen Full-Reload auslösen).

Ablauf bei einem Neustart:

1. Offene Jobs werden automatisch wieder aufgenommen.
2. Eine bereits vollstaendig geladene Datei wird wiederverwendet.
3. Bereits gesendete Telegram-Teile werden anhand ihrer Message-ID uebersprungen.
4. Nur der zum Abbruchzeitpunkt laufende Teil wird erneut hochgeladen.

Ein Deploy kostet damit hoechstens einen Teil, nie die ganze Queue.

## Betrieb

### Beide Dienste aktualisieren

Warte laufende Uploads ab. Führe dann im Projektverzeichnis aus

```bash
git pull --ff-only
./deploy.sh
```

Wenn das Update bereits lokal vorliegt, genügt `./deploy.sh`. Das Skript setzt
eine eingerichtete Installation mit `vod-uploader/.env`, dem Docker-Netzwerk
`n8n_n8n-network` und Docker Compose mit `--wait` voraus. Es prüft beide
Konfigurationen und baut beide Images vor dem ersten Neustart. Danach ersetzt
es zuerst den Uploader und dann Topic Search und wartet jeweils auf den
Healthcheck. Die eingebundenen Datenverzeichnisse und die Konfiguration bleiben
erhalten. Bei Fehlern stoppt das Skript ohne automatisches Rollback.

### Uploader einzeln verwalten

Im Verzeichnis `vod-uploader` gelten folgende Befehle.

```bash
# Bauen und starten
docker compose build
docker compose up -d

# Logs
docker compose logs -f vod_uploader

# Status (im Container, da der Port im Beispiel nicht nach aussen zeigt)
docker compose exec vod_uploader curl -s http://127.0.0.1:8080/health

# Rollback auf das vorherige Image
docker tag vod-uploader-vod_uploader:pre-state vod-uploader-vod_uploader:latest
docker compose up -d
```

- `stop_grace_period: 30s` gibt dem Bot Zeit, den aktuellen Teil zu beenden.
- Das Volume `./state_data` sollte in Backups enthalten sein, wenn laufende Jobs
  einen Neustart ueberleben sollen.
- Fuer Wartung laesst sich der Container jederzeit stoppen; offene Jobs werden
  beim naechsten Start fortgesetzt (die n8n-Requests laufen ins Leere und werden
  beim naechsten Workflow-Lauf wiederholt).

Die Vorschau beim Teilen der Suchseite verwendet `PUBLIC_SEARCH_URL` als öffentliche
Adresse (Standard: `https://02njtne.cserverhost.cloud/search`). Bei einer anderen
Domain oder einem anderen Pfad muss die Variable für `topic-search/docker-compose.yml`
entsprechend gesetzt werden. Die Suchseite und `/share.png` darunter müssen für
Messenger öffentlich erreichbar sein.

## Sicherheit

- Das Repository enthaelt **keine** Secrets: `.env`, `*.session`,
  `topics_cache.json`, `rss_data/`, `state_data/` und Cookies sind ignoriert.
- Der Dashboard-Zugang ist an Telegram-Handles gebunden; Sessions werden mit einer
  Obergrenze von max. 24h in `state.db` gespeichert (`HttpOnly`, `Secure`, `SameSite=Lax`),
  mutierende Dashboard-Requests prüfen zusätzlich `Origin`/`Sec-Fetch-Site` (CSRF-Schutz)
  und Login-Requests sind pro IP rate-limitiert.
- Für interne API-Endpunkte sollte `INTERNAL_API_TOKEN` gesetzt werden; der Endpunkt
  `/cookies/streamrecorder` verweigert ohne gesetzten Token grundsätzlich den Zugriff.
- Der Container sollte nicht ungeschuetzt im Internet stehen. Fuer oeffentliche
  Hosts empfiehlt sich ein vorgeschalteter Auth-Proxy (das Beispiel nutzt Traefik
  plus Forward-Auth fuer n8n).
- Streamrecorder-Cookies sind vollwertige Session-Token. Sie gehoeren in die
  n8n-Konfiguration, nicht in dieses Repository, und laufen regelmaessig ab.
- Bitte Rate-Limits und Nutzungsbedingungen der abgefragten Dienste beachten.

## Rechtliches & Lizenzstatus

**Dieses Projekt wird unter keiner Open-Source-Lizenz veroeffentlicht.**
Es ist oeffentlich einsehbar, aber es wird keine Erlaubnis zur Nutzung,
Vervielfaltigung, Veraenderung oder Weitergabe erteilt („all rights reserved“).
Copyright (c) 2026 protocatzk. Anfragen fuer eine Nutzung bitte ueber den
Repository-Eigentuemer.

Fremdkomponenten und ihre Lizenzen sind in
[`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) aufgefuehrt, inklusive der
vollstaendigen Lizenztexte. Das Docker-Image enthaelt unter anderem FFmpeg
(GPL-2.0-or-later, Debian-Build), Telethon (MIT) und aiohttp (Apache-2.0).
Der Downloaddienst notube.cc wird nur ueber HTTP angesprochen und ist nicht
Bestandteil des Images.

**Inhaltliche Verantwortung:** Das Tool laedt Videos von Drittanbietern. Wer es
betreibt, ist selbst dafuer verantwortlich, dass die Rechte an den Inhalten
vorliegen und die Nutzungsbedingungen von Streamrecorder, Telegram, rss.app und
den jeweiligen Plattformen eingehalten werden. Es werden keine Inhalte
mitgeliefert.

## Projektstruktur

```
.
├── README.md                  # diese Datei
├── THIRD_PARTY_NOTICES.md     # Lizenzen und Hinweise Dritter
├── .github/workflows/ci.yml   # GitHub Actions (Syntax-Check + pytest)
├── pytest.ini
├── scripts/                   # Import-/Migrations-/Archiv-Skripte
├── tests/                     # Automatisierte Test-Suite (pytest)
├── topic-search/              # Öffentliche Read-Only-VOD-Suche (aiohttp + FTS5)
│   ├── app.py
│   ├── static/                # index.html, share.png
│   ├── Dockerfile
│   └── docker-compose.yml
└── vod-uploader/
    ├── main.py                # aiohttp-Server, Dashboard, Upload-Pipeline
    ├── state_db.py            # SQLite-State-Store (Jobs, VOD-Index, FTS5, Sessions, Topics)
    ├── fast_uploader.py       # paralleler Telegram-Chunk-Upload
    ├── job_store.py           # persistenter Job-Spool mit Resume
    ├── rss_archiver.py        # rss.app-Polling
    ├── notube_downloader.py   # notube.cc-Download
    ├── streamrecorder_poller.py # direkter Streamrecorder-Poller
    ├── archive_maintenance.py # Duplikat-Scanner & Unmapped-Mapper
    ├── settings_store.py      # Laufzeit-Einstellungen
    ├── cookie_manager.py      # Cookie-Verwaltung
    ├── telegram_reports.py    # angepinnte Topic-Übersicht & Digest
    ├── topic_manager.py       # Forum-Topics und Alias-Cache
    ├── auth_utils.py          # Token-Auth, CSRF-Prüfung, Cookie-Parser
    ├── templates/             # login, dashboard, topics, archive, settings
    ├── static/                # CSS/JS des Dashboards
    ├── Dockerfile             # Multi-Stage-Build (Python 3.12-slim)
    ├── docker-compose.yml
    ├── requirements.txt
    ├── requirements-dev.txt
    └── README.md              # Details zu RSS, Umgebungsvariablen, Topics
```

## Fehlersuche

| Problem | Ursache / Loesung |
|---|---|
| `Keine RSS-Feeds konfiguriert` | Weder `RSS_FEED_URLS` noch OPML gesetzt bzw. `RSS_FEED_TITLES` passt nicht |
| `Streamrecorder: Login-Seite ...` | Session-Cookie im n8n-Workflow abgelaufen – Cookie erneuern |
| `401 Unauthorized` am Dashboard | Session abgelaufen (Neustart) – neu per Telegram einloggen |
| n8n-Button liefert `Nicht verfuegbar` | `N8N_WEBHOOKS` leer oder Webhook im Workflow nicht aktiv |
| `202 duplicate` im n8n-Log | Job laeuft bereits oder wurde bereits hochgeladen (gewollt) |
| `NOTUBE COOKIE FEHLT` / notube-Fehler | `vod-uploader/ytdlp/notube_cookies.txt` ablegen bzw. erneuern, danach **Retries zurücksetzen**. Details in `vod-uploader/README.md`. |
| RSS-Queue haengt an Dauerfehlern | Retry-Frist (`RSS_RETRY_MAX_AGE_DAYS`), Live-Frist (`RSS_LIVE_MAX_AGE_DAYS`) und Retry-Budget (`RSS_MAX_RETRIES_PER_POLL`) pruefen |
| Upload haengt nach Neustart | Log auf `Setze gespeicherten Job fort` pruefen; Teile mit Message-ID werden uebersprungen |
| Queue haengt an einem Job | Im Dashboard abbrechen (Button am aktiven Job); Details siehe `vod-uploader/README.md` |
| Splitting schlaegt fehl | FFmpeg-Meldung im Log; Job-Verzeichnis in `state_data/jobs/<key>` pruefen |

### Wiederholte Mini-Clips im Telegram-Archiv bereinigen

Falls keine Benutzersession konfiguriert ist, im Verzeichnis `vod-uploader` einmal
mit einem Telegram-Benutzerkonto anmelden. Telefonnummer, Code und ggf. 2FA-Passwort
nur im eigenen Terminal eingeben. Die separate Sitzung bleibt in
`session_data/mini_cleanup_user.session` und hat für dieses Skript Vorrang.
Der Uploader verwendet weiterhin seine bisherige Anmeldung.

```bash
docker compose exec vod_uploader python cleanup_mini_parts.py --login
```

Für alle konfigurierten Chats ab heute 00:00 Uhr Berliner Zeit zunächst die
Vorschau starten. Die zweite Zeile löscht bestätigte Kopien unwiderruflich.

```bash
docker compose exec vod_uploader python cleanup_mini_parts.py --all --today
docker compose exec vod_uploader python cleanup_mini_parts.py --all --today --apply
```

Maßgeblich ist der Versandzeitpunkt im jeweiligen Telegram-Chat. Die Grenze
wird bei jedem Start neu bestimmt. Serien mit Teilen vor Mitternacht werden
als unvollständig übersprungen.

Im Verzeichnis `vod-uploader` nach dem Deployment den gesamten Verlauf aller
konfigurierten Channels und des Forums prüfen. Die Benutzersession muss Zugriff
auf alle Chats haben. Der vollständige Scan kann bei großen Archiven lange dauern.

```bash
docker compose exec vod_uploader python cleanup_mini_parts.py --all
```

Alle erkannten Kopien in einem Durchlauf unwiderruflich löschen (Löschrechte
und aktiver SQLite-Index erforderlich). Der Befehl prüft den Verlauf erneut.

```bash
docker compose exec vod_uploader python cleanup_mini_parts.py --all --apply
```

Mit `--limit 50000` lässt sich auch im Sammelmodus die Suche auf die neuesten
50000 Nachrichten je Chat begrenzen. Für eine einzelne Aufnahme statt `--all`
etwa `--recording 281275185` verwenden. Ohne `--all` gilt standardmäßig ein
Limit von 5000 Nachrichten je Chat. Ohne `--apply` bleibt es bei der Vorschau.

Nur vollständige, eindeutig nummerierte Serien werden geprüft. Nach einem mindestens
60 Sekunden langen Teil müssen mindestens drei kurze Endstücke folgen (je höchstens
10 Sekunden und 8 MiB). Das Skript lädt diese Clips zum Vergleich in den Speicher.
Pro identischem Dateiinhalt bleibt das erste Exemplar erhalten.

Bestätigte Löschungen werden aus den Nachrichtenlisten im SQLite-Forumindex entfernt.
Die ursprünglichen Telegram-Beschriftungen bleiben unverändert. Bei einem Abbruch
können einzelne Chats schon bereinigt sein.
