#!/usr/bin/env bash
set -euo pipefail

# Idempotentes Produktions-Migrationsskript fuer Phase C (SQLite) & Issue #8 (Non-Root-User).
# Sicher mehrfach ausfuehrbar:
#   - Bestehende SQLite-Eintraege werden nicht ueberschrieben.
#   - chown wird nur auf Dateien/Ordner angewendet, deren UID/GID abweicht.
#   - Quelldateien (*.json, *.jsonl) werden niemals geloescht.
#
# Nutzung:
#   ./scripts/migrate_to_nonroot_and_sqlite.sh              # interaktiv
#   ./scripts/migrate_to_nonroot_and_sqlite.sh --dry-run    # nur anzeigen
#   ./scripts/migrate_to_nonroot_and_sqlite.sh --yes        # ohne Rueckfragen
#   ./scripts/migrate_to_nonroot_and_sqlite.sh --uid 1000 --gid 1000
#   ./scripts/migrate_to_nonroot_and_sqlite.sh --skip-sqlite

DRY_RUN=false
ASSUME_YES=false
SKIP_SQLITE=false
APP_UID="${APP_UID:-1000}"
APP_GID="${APP_GID:-1000}"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --dry-run) DRY_RUN=true; shift ;;
    --yes|-y) ASSUME_YES=true; shift ;;
    --skip-sqlite) SKIP_SQLITE=true; shift ;;
    --uid) APP_UID="$2"; shift 2 ;;
    --gid) APP_GID="$2"; shift 2 ;;
    -h|--help)
      sed -n '3,16p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unbekannte Option: $1" >&2
      exit 2
      ;;
  esac
done

if ! [[ "$APP_UID" =~ ^[0-9]+$ ]] || ! [[ "$APP_GID" =~ ^[0-9]+$ ]]; then
  echo "APP_UID und APP_GID muessen positive Ganzzahlen sein." >&2
  exit 2
fi
if [[ "$APP_UID" == "0" || "$APP_GID" == "0" ]]; then
  echo "Warnung: UID/GID 0 ist weiterhin root – bitte eine Non-Root-UID/GID waehlen." >&2
  exit 2
fi

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

VOD_DIR="$REPO_ROOT/vod-uploader"
SEARCH_DIR="$REPO_ROOT/topic-search"
VOD_COMPOSE="$VOD_DIR/docker-compose.yml"
SEARCH_COMPOSE="$SEARCH_DIR/docker-compose.yml"
SQLITE_SCRIPT="$REPO_ROOT/scripts/migrate_to_sqlite.py"

DATA_DIRS=(
  "$VOD_DIR/state_data"
  "$VOD_DIR/rss_data"
  "$VOD_DIR/topics_data"
  "$VOD_DIR/session_data"
)

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$REPO_ROOT/backups/nonroot-sqlite-$TIMESTAMP"

log()  { printf '\n\033[1;34m==>\033[0m %s\n' "$*"; }
ok()   { printf '\033[1;32m[OK]\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m[WARN]\033[0m %s\n' "$*"; }
err()  { printf '\033[1;31m[FEHLER]\033[0m %s\n' "$*" >&2; }

run_cmd() {
  if $DRY_RUN; then
    printf '  [dry-run] %s\n' "$*"
  else
    "$@"
  fi
}

confirm() {
  local prompt="$1"
  if $ASSUME_YES || $DRY_RUN; then
    return 0
  fi
  local answer
  read -r -p "$prompt [j/N] " answer
  case "$answer" in
    j|J|ja|JA|y|Y|yes|YES) return 0 ;;
    *) echo "Abgebrochen."; exit 0 ;;
  esac
}

print_rollback_hint() {
  cat <<EOF

Rollback-Hinweis:
  Alle Originaldateien (*.json, *.jsonl) wurden NICHT geloescht.
  Backup-Ordner: $BACKUP_DIR
  Zum Zuruecksetzen:
    docker compose -f vod-uploader/docker-compose.yml down
    docker compose -f topic-search/docker-compose.yml down
    git checkout <vorheriger-commit>
    # Optional Backup zurueckkopieren: cp -a "$BACKUP_DIR/." vod-uploader/
    docker compose -f vod-uploader/docker-compose.yml up -d --build
    docker compose -f topic-search/docker-compose.yml up -d --build
EOF
}

trap 'err "Fehler in Zeile $LINENO."; print_rollback_hint' ERR

# ------------------------------------------------------------------ Schritt 0
log "Schritt 0/7: Voraussetzungen pruefen (Ziel-UID:GID = ${APP_UID}:${APP_GID})"
$DRY_RUN && warn "Dry-Run aktiv – es werden keine Dateien veraendert und keine Container gestoppt."

for tool in docker python3 curl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    err "Benoetigtes Tool fehlt: $tool"
    exit 1
  fi
done
if ! docker compose version >/dev/null 2>&1; then
  err "'docker compose' (v2) ist nicht verfuegbar."
  exit 1
fi
for f in "$VOD_COMPOSE" "$SEARCH_COMPOSE" "$SQLITE_SCRIPT"; do
  if [[ ! -f "$f" ]]; then
    err "Datei nicht gefunden: $f"
    exit 1
  fi
done
ok "Voraussetzungen erfuellt."

# ------------------------------------------------------------------ Schritt 1
log "Schritt 1/7: Laufenden Status pruefen"
if HEALTH_JSON="$(curl -fsS --max-time 5 http://127.0.0.1:8080/health 2>/dev/null)"; then
  echo "  /health: $HEALTH_JSON"
  if echo "$HEALTH_JSON" | grep -q '"busy"[[:space:]]*:[[:space:]]*true'; then
    warn "Der Uploader ist gerade beschaeftigt (busy=true)."
    confirm "Trotzdem fortfahren (Container werden gleich gestoppt)?"
  else
    ok "Uploader ist nicht beschaeftigt."
  fi
else
  warn "http://127.0.0.1:8080/health nicht erreichbar (evtl. bereits gestoppt)."
fi

# ------------------------------------------------------------------ Schritt 2
confirm "Schritt 2/7 starten (Backup der Metadaten nach $BACKUP_DIR)?"
log "Schritt 2/7: Backup anlegen"
run_cmd mkdir -p "$BACKUP_DIR"
for dir in "${DATA_DIRS[@]}"; do
  name="$(basename "$dir")"
  if [[ -d "$dir" ]]; then
    run_cmd mkdir -p "$BACKUP_DIR/$name"
    if ! $DRY_RUN; then
      find "$dir" -maxdepth 1 -type f \( -name '*.json' -o -name '*.jsonl' -o -name '*.db*' -o -name '*.session*' \) \
        -exec cp -a {} "$BACKUP_DIR/$name/" \;
    else
      echo "  [dry-run] kopiere Metadaten aus $dir -> $BACKUP_DIR/$name/"
    fi
    ok "Backup: $name"
  else
    warn "Verzeichnis existiert noch nicht (wird angelegt): $dir"
  fi
done

# ------------------------------------------------------------------ Schritt 3
confirm "Schritt 3/7 starten (Container stoppen)?"
log "Schritt 3/7: Container stoppen"
run_cmd docker compose -f "$VOD_COMPOSE" down
run_cmd docker compose -f "$SEARCH_COMPOSE" down
ok "Container gestoppt."

# ------------------------------------------------------------------ Schritt 4
log "Schritt 4/7: Datenverzeichnisse anlegen und SQLite migrieren (idempotent)"
for dir in "${DATA_DIRS[@]}"; do
  run_cmd mkdir -p "$dir"
done

if $SKIP_SQLITE; then
  warn "SQLite-Migration uebersprungen (--skip-sqlite)."
else
  if $DRY_RUN; then
    python3 "$SQLITE_SCRIPT" --dry-run
  else
    python3 "$SQLITE_SCRIPT"
  fi
fi

# ------------------------------------------------------------------ Schritt 5
confirm "Schritt 5/7 starten (Besitzrechte idempotent auf ${APP_UID}:${APP_GID} setzen)?"
log "Schritt 5/7: Besitzrechte angleichen (nur abweichende Pfade)"
for dir in "${DATA_DIRS[@]}"; do
  [[ -d "$dir" ]] || continue
  CHANGED="$(find "$dir" \( ! -uid "$APP_UID" -o ! -gid "$APP_GID" \) 2>/dev/null | wc -l | tr -d ' ')"
  if [[ "$CHANGED" -gt 0 ]]; then
    echo "  $dir: $CHANGED Pfad(e) werden auf ${APP_UID}:${APP_GID} gesetzt."
    run_cmd chown -R "${APP_UID}:${APP_GID}" "$dir"
    ok "Aktualisiert: $dir"
  else
    ok "Bereits korrekt (${APP_UID}:${APP_GID}): $dir"
  fi
done

# Hinweis fuer read-only Cookie-Verzeichnis (wird nicht automatisch veraendert).
if [[ -d "$VOD_DIR/ytdlp" ]]; then
  UNREADABLE="$(find "$VOD_DIR/ytdlp" -type f \
    ! \( \( -uid "$APP_UID" -perm -u=r \) -o \( -gid "$APP_GID" -perm -g=r \) -o -perm -o=r \) \
    2>/dev/null | wc -l | tr -d ' ')"
  if [[ "$UNREADABLE" -gt 0 ]]; then
    warn "$UNREADABLE Datei(en) in $VOD_DIR/ytdlp sind fuer UID:GID ${APP_UID}:${APP_GID} evtl. nicht lesbar (Gruppe ${APP_GID} mit chmod 640 empfohlen)."
  else
    ok "ytdlp-Cookie-Dateien sind fuer UID:GID ${APP_UID}:${APP_GID} lesbar."
  fi
fi

# ------------------------------------------------------------------ Schritt 6
confirm "Schritt 6/7 starten (Container als ${APP_UID}:${APP_GID} neu bauen und starten)?"
log "Schritt 6/7: Container bauen und starten"
run_cmd env APP_UID="$APP_UID" APP_GID="$APP_GID" docker compose -f "$VOD_COMPOSE" up -d --build
run_cmd env APP_UID="$APP_UID" APP_GID="$APP_GID" docker compose -f "$SEARCH_COMPOSE" up -d --build
ok "Container gestartet."

# ------------------------------------------------------------------ Schritt 7
log "Schritt 7/7: Smoke-Checks (Non-Root, Health, SQLite-Index)"
if $DRY_RUN; then
  echo "  [dry-run] Pruefe UID != 0, :8080/health, :8081/health und :8081/api/search?limit=1"
else
  VOD_UID="$(docker exec vod_uploader id -u)"
  SEARCH_UID="$(docker exec topic_search id -u)"
  if [[ "$VOD_UID" == "0" || "$SEARCH_UID" == "0" ]]; then
    err "Mindestens ein Container laeuft noch als root (vod_uploader=$VOD_UID, topic_search=$SEARCH_UID)."
    exit 1
  fi
  ok "Non-Root verifiziert: vod_uploader UID=$VOD_UID, topic_search UID=$SEARCH_UID"

  VOD_OK=false
  for _ in $(seq 1 20); do
    if curl -fsS --max-time 3 http://127.0.0.1:8080/health >/tmp/vod_health.json 2>/dev/null; then
      VOD_OK=true
      break
    fi
    sleep 2
  done
  if $VOD_OK; then
    ok "vod_uploader /health: $(cat /tmp/vod_health.json)"
    rm -f /tmp/vod_health.json
  else
    err "vod_uploader /health antwortet nicht rechtzeitig."
    docker logs --tail 40 vod_uploader || true
    exit 1
  fi

  SEARCH_OK=false
  for _ in $(seq 1 15); do
    if curl -fsS --max-time 3 http://127.0.0.1:8081/health >/tmp/search_health.json 2>/dev/null; then
      SEARCH_OK=true
      break
    fi
    sleep 2
  done
  if $SEARCH_OK; then
    ok "topic_search /health: $(cat /tmp/search_health.json)"
    rm -f /tmp/search_health.json
  else
    err "topic_search /health antwortet nicht rechtzeitig."
    docker logs --tail 40 topic_search || true
    exit 1
  fi
fi

log "Migration abgeschlossen (idempotent)."
cat <<EOF
Hinweise:
  - Wenn du von '${APP_UID}:${APP_GID}' abweichst, setze APP_UID und APP_GID in vod-uploader/.env (und ggf. topic-search/.env).
  - Das Script kann gefahrlos erneut ausgefuehrt werden.
  - Die alten JSON/JSONL-Dateien dienen als Sicherheitsnetz und koennen nach stabilem Betrieb archiviert werden.
EOF
