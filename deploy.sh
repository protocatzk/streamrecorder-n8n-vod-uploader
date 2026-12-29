#!/usr/bin/env bash
# Vorhandene Installation aus dem aktuellen Checkout aktualisieren.
set -euo pipefail
cd "$(dirname "${BASH_SOURCE[0]}")"

if [[ ! -f vod-uploader/.env ]]; then
    echo "vod-uploader/.env fehlt. Bitte zuerst die Ersteinrichtung laut README abschließen." >&2
    exit 1
fi

services=(vod-uploader topic-search)
compose() {
    local directory=$1
    shift
    (cd "$directory" && docker compose "$@")
}

docker compose version
docker network inspect n8n_n8n-network >/dev/null
for directory in "${services[@]}"; do
    compose "$directory" config --quiet
done
# Beide Builds abschließen, bevor laufende Container ersetzt werden.
for directory in "${services[@]}"; do
    compose "$directory" build --pull
done
for directory in "${services[@]}"; do
    compose "$directory" up -d --no-build --force-recreate --wait --wait-timeout 180
done
echo "VOD-Uploader und Topic Search sind einsatzbereit."
