#!/usr/bin/env bash
set -euo pipefail

# Schrittweise Produktions-Migration für Phase A (Single-File-Bind-Mounts -> Verzeichnis-Mounts).
# Nutzung:
#   ./scripts/migrate_volume_mounts.sh            # interaktiv (Standard)
#   ./scripts/migrate_volume_mounts.sh --dry-run  # zeigt nur an, was passieren würde
#   ./scripts/migrate_volume_mounts.sh --yes      # ohne Rückfragen durchlaufen

DRY_RUN=false
ASSUME_YES=false

for arg in "$@"; do
  case "$arg" in
    --dry-run) DRY_RUN=true ;;
    --yes|-y) ASSUME_YES=true ;;
    -h|--help)
      sed -n '3,7p' "$0" | sed 's/^# \{0,1\}//'
      exit 0
      ;;
    *)
      echo "Unbekannte Option: $arg" >&2
      exit 2
      ;;
  esac
done

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"
cd "$REPO_ROOT"

VOD_DIR="$REPO_ROOT/vod-uploader"
SEARCH_DIR="$REPO_ROOT/topic-search"
VOD_COMPOSE="$VOD_DIR/docker-compose.yml"
SEARCH_COMPOSE="$SEARCH_DIR/docker-compose.yml"

OLD_TOPICS="$VOD_DIR/topics_cache.json"
OLD_SESSION="$VOD_DIR/vod_bot_session.session"
NEW_TOPICS_DIR="$VOD_DIR/topics_data"
NEW_SESSION_DIR="$VOD_DIR/session_data"
NEW_TOPICS="$NEW_TOPICS_DIR/topics_cache.json"
NEW_SESSION="$NEW_SESSION_DIR/vod_bot_session.session"

TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
BACKUP_DIR="$REPO_ROOT/backups/volume-migration-$TIMESTAMP"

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
  Die alten Einzeldateien wurden NICHT gelöscht.
  Backup-Ordner: $BACKUP_DIR
  Zum Zurückgehen auf den alten Stand:
    docker compose -f vod-uploader/docker-compose.yml down
    docker compose -f topic-search/docker-compose.yml down
    git checkout <vorheriger-commit>
    docker compose -f vod-uploader/docker-compose.yml up -d --build
    docker compose -f topic-search/docker-compose.yml up -d --build
EOF
}

trap 'err "Fehler in Zeile $LINENO."; print_rollback_hint' ERR

# ------------------------------------------------------------------ Schritt 0
log "Schritt 0/6: Voraussetzungen prüfen"
echo "Repo-Verzeichnis: $REPO_ROOT"
$DRY_RUN && warn "Dry-Run aktiv – es werden keine Dateien verändert und keine Container gestoppt."

for tool in docker curl; do
  if ! command -v "$tool" >/dev/null 2>&1; then
    err "Benötigtes Tool fehlt: $tool"
    exit 1
  fi
done
if ! docker compose version >/dev/null 2>&1; then
  err "'docker compose' (v2) ist nicht verfügbar."
  exit 1
fi
for f in "$VOD_COMPOSE" "$SEARCH_COMPOSE"; do
  if [[ ! -f "$f" ]]; then
    err "Compose-Datei nicht gefunden: $f"
    exit 1
  fi
done
ok "Voraussetzungen erfüllt."

# ------------------------------------------------------------------ Schritt 1
log "Schritt 1/6: Laufenden Uploader-Status prüfen"
if HEALTH_JSON="$(curl -fsS --max-time 5 http://127.0.0.1:8080/health 2>/dev/null)"; then
  echo "  /health: $HEALTH_JSON"
  if echo "$HEALTH_JSON" | grep -q '"busy"[[:space:]]*:[[:space:]]*true'; then
    warn "Der Uploader ist gerade beschäftigt (busy=true)."
    confirm "Trotzdem fortfahren (Container werden gleich gestoppt)?"
  else
    ok "Uploader ist nicht beschäftigt."
  fi
else
  warn "http://127.0.0.1:8080/health nicht erreichbar (evtl. schon gestoppt)."
fi

confirm "Schritt 2/6 starten (Backup der aktuellen Dateien anlegen)?"

# ------------------------------------------------------------------ Schritt 2
log "Schritt 2/6: Backup nach $BACKUP_DIR"
run_cmd mkdir -p "$BACKUP_DIR"
if [[ -f "$OLD_TOPICS" ]]; then
  run_cmd cp -a "$OLD_TOPICS" "$BACKUP_DIR/topics_cache.json"
  ok "Backup: topics_cache.json"
else
  warn "Nicht gefunden (übersprungen): $OLD_TOPICS"
fi
if [[ -f "$OLD_SESSION" ]]; then
  run_cmd cp -a "$OLD_SESSION" "$BACKUP_DIR/vod_bot_session.session"
  ok "Backup: vod_bot_session.session"
else
  warn "Nicht gefunden (übersprungen): $OLD_SESSION"
fi

confirm "Schritt 3/6 starten (vod_uploader und topic_search stoppen)?"

# ------------------------------------------------------------------ Schritt 3
log "Schritt 3/6: Container stoppen"
run_cmd docker compose -f "$VOD_COMPOSE" down
run_cmd docker compose -f "$SEARCH_COMPOSE" down
ok "Container gestoppt."

confirm "Schritt 4/6 starten (Dateien in topics_data/ und session_data/ kopieren)?"

# ------------------------------------------------------------------ Schritt 4
log "Schritt 4/6: Neue Verzeichnis-Mounts befüllen"
run_cmd mkdir -p "$NEW_TOPICS_DIR" "$NEW_SESSION_DIR"

if [[ -f "$NEW_TOPICS" ]]; then
  warn "Ziel existiert bereits und wird NICHT überschrieben: $NEW_TOPICS"
elif [[ -f "$OLD_TOPICS" ]]; then
  run_cmd cp -a "$OLD_TOPICS" "$NEW_TOPICS"
  ok "Kopiert: $NEW_TOPICS"
else
  warn "Keine bestehende topics_cache.json gefunden – wird beim Start neu angelegt."
fi

if [[ -f "$NEW_SESSION" ]]; then
  warn "Ziel existiert bereits und wird NICHT überschrieben: $NEW_SESSION"
elif [[ -f "$OLD_SESSION" ]]; then
  run_cmd cp -a "$OLD_SESSION" "$NEW_SESSION"
  ok "Kopiert: $NEW_SESSION"
else
  warn "Keine bestehende vod_bot_session.session gefunden."
fi

# ------------------------------------------------------------------ Schritt 5
confirm "Schritt 5/6 starten (Container neu bauen und starten)?"

log "Schritt 5/6: Container neu bauen und starten"
run_cmd docker compose -f "$VOD_COMPOSE" up -d --build
run_cmd docker compose -f "$SEARCH_COMPOSE" up -d --build
ok "Container gestartet."

# ------------------------------------------------------------------ Schritt 6
log "Schritt 6/6: Smoke-Checks"
if $DRY_RUN; then
  echo "  [dry-run] Healthchecks auf :8080/health, :8081/health und :8081/api/search?limit=1"
else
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
    echo "  /api/search?limit=1: $(curl -fsS --max-time 5 'http://127.0.0.1:8081/api/search?limit=1' | head -c 300)"
  else
    err "topic_search /health antwortet nicht rechtzeitig."
    docker logs --tail 40 topic_search || true
    exit 1
  fi
fi

log "Migration abgeschlossen."
cat <<EOF
Nächste Schritte (optional):
  1. Nach 1–2 Tagen stabilem Betrieb alte Einzeldateien aufräumen:
       rm -i vod-uploader/topics_cache.json vod-uploader/vod_bot_session.session
  2. Phase B (API-Auth scharfschalten):
       - Token erzeugen: openssl rand -hex 32
       - In vod-uploader/.env setzen: INTERNAL_API_TOKEN=<token>
       - In n8n-HTTP-Nodes Header setzen: X-API-Token: <token>
       - Container neu starten: docker compose -f vod-uploader/docker-compose.yml up -d
EOF
