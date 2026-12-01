#!/usr/bin/env bash
# Create a verified backup of the Hindsight database.
#
# Prefers the upstream-managed backup interface
# (`hindsight-admin backup`), which is schema-aware and independent of the
# container's internal PostgreSQL layout. Falls back to pg_dump only when the
# admin CLI is unavailable.
#
# Usage: hindsight_backup_cron.sh [--mode basic|production] [--output DIR]
#
# Writes:  <output>/<timestamp>-<uuid>/hindsight-backup.zip
#          <output>/<timestamp>-<uuid>/manifest.json
#          <output>/<timestamp>-<uuid>/hindsight-backup.zip.sha256
#
# Directory mode 0700, files 0600: backups contain full personal memory and
# project data, so access must not depend on the process umask.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

MODE="basic"
OUTPUT="${HINDSIGHT_BACKUP_DIR:-$HOME/.hindsight/backups}"
while (($#)); do
  case "$1" in
    --mode)   [[ $# -ge 2 ]] || { echo "Missing value for --mode" >&2; exit 2; }; MODE="$2"; shift 2 ;;
    --output) [[ $# -ge 2 ]] || { echo "Missing value for --output" >&2; exit 2; }; OUTPUT="$2"; shift 2 ;;
    --help|-h)
      echo "Usage: $0 [--mode basic|production] [--output DIR]"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done
case "$MODE" in basic|production) ;; *) echo "Invalid mode: $MODE" >&2; exit 2 ;; esac

COMPOSE_DIR="$REPO_ROOT/deploy/compose/$MODE"
COMPOSE_FILE="$COMPOSE_DIR/hindsight.yaml"
ENV_FILE="$COMPOSE_DIR/.env"
[[ -f "$COMPOSE_FILE" ]] || { echo "Compose file not found: $COMPOSE_FILE" >&2; exit 1; }

# ── Locate the running Hindsight container for this profile ──────────────
# Discovery is scoped to the compose SERVICE of the compose PROJECT: a
# `docker ps --filter name=hindsight` substring match also hits the llama.cpp
# sidecar (hindsight-llama), and backing up the model sidecar is wrong.
# Fail closed: no container, or an ambiguous one, is an error.
PROJECT="hindsight"
[[ "$MODE" == "production" ]] && PROJECT="hindsight-prod"

container="$(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" -p "$PROJECT" \
              ps -q hindsight 2>/dev/null | grep -v '^[[:space:]]*$' || true)"
container_count="$(printf '%s\n' "$container" | grep -c . || true)"
if [[ "$container_count" -eq 0 ]]; then
  echo "No running Hindsight container (compose service 'hindsight', project $PROJECT)" >&2
  exit 1
fi
if [[ "$container_count" -gt 1 ]]; then
  echo "Ambiguous: compose service 'hindsight' resolves to $container_count containers:" >&2
  printf '  %s\n' $container >&2
  exit 1
fi
container="$(printf '%s\n' "$container" | head -1)"

# The backup id carries a UUID: a second-resolution timestamp alone can
# collide, and a collision would overwrite an existing backup.
STAMP="$(date -u +%Y%m%dT%H%M%SZ)"
UUID="$(cat /proc/sys/kernel/random/uuid 2>/dev/null || echo "$$-$(date +%s%N)")"
BACKUP_ID="${STAMP}-${UUID}"
DEST_DIR="$OUTPUT/$BACKUP_ID"
[[ -e "$DEST_DIR" ]] && { echo "Refusing to overwrite existing backup: $DEST_DIR" >&2; exit 1; }
mkdir -p "$DEST_DIR"
chmod 700 "$OUTPUT" 2>/dev/null || true
chmod 700 "$DEST_DIR"
BACKUP_FILE="$DEST_DIR/hindsight-backup.zip"

echo "==> Backing up Hindsight (mode=$MODE, container=$container) to $BACKUP_FILE"

# ── Upstream-managed backup (preferred: schema-aware, layout-independent) ──
if docker exec -i "$container" hindsight-admin backup /tmp/hindsight-backup.zip >/dev/null 2>&1; then
  docker cp "$container:/tmp/hindsight-backup.zip" "$BACKUP_FILE" >/dev/null
  docker exec "$container" rm -f /tmp/hindsight-backup.zip >/dev/null 2>&1 || true
  METHOD="hindsight-admin backup"
else
  echo "    upstream backup unavailable, falling back to pg_dump" >&2
  METHOD="pg_dump"
  if [[ "$MODE" == "production" ]]; then
    DUMP_CMD=(docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE"
              exec -T db pg_dump -U hindsight -d hindsight -Fc)
  else
    # Basic: embedded pg0 inside the Hindsight container. Locate pg_dump at
    # runtime instead of hardcoding the installation version directory.
    PG_BIN="$(docker exec "$container" bash -lc \
      "ls -d /home/hindsight/.pg0/installation/*/bin/pg_dump 2>/dev/null | sort -V | tail -1" || true)"
    [[ -n "$PG_BIN" ]] || { echo "Could not locate pg_dump inside $container" >&2; exit 1; }
    DUMP_CMD=(docker exec "$container" bash -lc
              "PGPASSWORD=\${POSTGRES_PASSWORD:-hindsight} '$PG_BIN' -U hindsight -h 127.0.0.1 -d hindsight -Fc")
  fi
  "${DUMP_CMD[@]}" > "$BACKUP_FILE"
fi

[[ -s "$BACKUP_FILE" ]] || { echo "Backup produced an empty file" >&2; exit 1; }
chmod 600 "$BACKUP_FILE"

# ── Integrity + metadata ────────────────────────────────────────────────
DIGEST="$(sha256sum "$BACKUP_FILE" | cut -d' ' -f1)"
printf '%s  %s\n' "$DIGEST" "$(basename "$BACKUP_FILE")" > "$BACKUP_FILE.sha256"
chmod 600 "$BACKUP_FILE.sha256"

IMAGE_DIGEST="$(docker inspect "$container" --format '{{.Image}}' 2>/dev/null || echo unknown)"
IMAGE_REF="$(docker inspect "$container" --format '{{.Config.Image}}' 2>/dev/null || echo unknown)"
# Version comes from the API's /version endpoint (the package is not installed
# under a predictable distribution name inside the image).
HINDSIGHT_VERSION="$(docker exec "$container" python3 -c \
  "import urllib.request,json; print(json.load(urllib.request.urlopen('http://127.0.0.1:8888/version',timeout=5)).get('api_version','unknown'))" 2>/dev/null || echo unknown)"

cat > "$DEST_DIR/manifest.json" <<JSON
{
  "backup_version": "1.0",
  "backup_id": "$BACKUP_ID",
  "deployment_mode": "$MODE",
  "hindsight_version": "$HINDSIGHT_VERSION",
  "image_reference": "$IMAGE_REF",
  "image_id": "$IMAGE_DIGEST",
  "created_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "backup_method": "$METHOD",
  "artifact": "$(basename "$BACKUP_FILE")",
  "backup_checksum": "sha256:$DIGEST",
  "size_bytes": $(stat -c%s "$BACKUP_FILE"),
  "restore_verified": false
}
JSON
chmod 600 "$DEST_DIR/manifest.json"

echo "==> Backup complete"
echo "    artifact : $BACKUP_FILE"
echo "    sha256   : $DIGEST"
echo "    manifest : $DEST_DIR/manifest.json"
