#!/usr/bin/env bash
# Verify a Hindsight backup artifact and (optionally) prove it restores.
#
# Usage: hindsight_restore.sh --backup DIR_OR_FILE [--verify-only]
#                               [--restore-to-container NAME] [--yes]
#
# --verify-only     check checksum + manifest, do not restore
# --restore-to-container NAME
#                    restore into a THROWAWAY container (recovery drill):
#                    the artifact is restored there and the schema is queried,
#                    so the production instance is never touched. The
#                    throwaway container is removed afterwards.
#
# Recovery drill writes a report next to the artifact:
#   <artifact>.restore-report.json  {"restore_verified": true, ...}
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"

TARGET=""
VERIFY_ONLY=0
RESTORE_CONTAINER=""
ASSUME_YES=0
while (($#)); do
  case "$1" in
    --backup)                [[ $# -ge 2 ]] || { echo "Missing value for --backup" >&2; exit 2; }; TARGET="$2"; shift 2 ;;
    --verify-only)           VERIFY_ONLY=1; shift ;;
    --restore-to-container)  [[ $# -ge 2 ]] || { echo "Missing value for --restore-to-container" >&2; exit 2; }; RESTORE_CONTAINER="$2"; shift 2 ;;
    --yes|-y)                ASSUME_YES=1; shift ;;
    --help|-h)
      echo "Usage: $0 --backup DIR_OR_FILE [--verify-only] [--restore-to-container NAME] [--yes]"
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done
[[ -n "$TARGET" ]] || { echo "--backup is required" >&2; exit 2; }

if [[ -d "$TARGET" ]]; then
  DIR="$TARGET"
  # A backup directory holds exactly ONE artifact. `head -1` would silently
  # pick the first of several, which is how the wrong data gets restored.
  mapfile -t ARTIFACTS < <(find "$DIR" -maxdepth 1 -type f \( -name '*.zip' -o -name '*.dump' \) | sort)
  if [[ "${#ARTIFACTS[@]}" -eq 0 ]]; then
    echo "No backup artifact found in $DIR" >&2; exit 1
  fi
  if [[ "${#ARTIFACTS[@]}" -gt 1 ]]; then
    echo "Ambiguous backup directory $DIR holds ${#ARTIFACTS[@]} artifacts:" >&2
    printf '  %s\n' "${ARTIFACTS[@]}" >&2
    echo "A backup directory must hold exactly one artifact." >&2
    exit 1
  fi
  ARTIFACT="${ARTIFACTS[0]}"
  MANIFEST="$DIR/manifest.json"
else
  ARTIFACT="$TARGET"
  DIR="$(dirname "$ARTIFACT")"
  MANIFEST="$DIR/manifest.json"
  # Even for an explicit file, the directory must not hold a second artifact.
  mapfile -t SIBLINGS < <(find "$DIR" -maxdepth 1 -type f \( -name '*.zip' -o -name '*.dump' \) | sort)
  if [[ "${#SIBLINGS[@]}" -gt 1 ]]; then
    echo "Ambiguous backup directory $DIR holds ${#SIBLINGS[@]} artifacts:" >&2
    printf '  %s\n' "${SIBLINGS[@]}" >&2
    echo "A backup directory must hold exactly one artifact." >&2
    exit 1
  fi
fi
[[ -f "$ARTIFACT" ]] || { echo "Artifact not found: $ARTIFACT" >&2; exit 1; }

REPORT="$ARTIFACT.restore-report.json"

echo "==> Verifying artifact: $ARTIFACT"

# ── 1. Checksum (fail closed: a missing sidecar is a failed backup) ──────
SHA_FILE="$ARTIFACT.sha256"
if [[ ! -f "$SHA_FILE" ]]; then
  echo "    ✗ no .sha256 sidecar next to $ARTIFACT" >&2
  CHECKSUM_OK=false
else
  EXPECTED="$(cut -d' ' -f1 < "$SHA_FILE")"
  ACTUAL="$(sha256sum "$ARTIFACT" | cut -d' ' -f1)"
  if [[ "$EXPECTED" != "$ACTUAL" ]]; then
    echo "    ✗ checksum mismatch: expected $EXPECTED, got $ACTUAL" >&2
    exit 1
  fi
  echo "    ✓ checksum matches ($ACTUAL)"
  CHECKSUM_OK=true
fi

# ── 2. Manifest (must exist and be valid JSON) ─────────────────────────
if [[ -f "$MANIFEST" ]]; then
  if ! python3 -c 'import json,sys; json.load(open(sys.argv[1]))' "$MANIFEST" 2>/dev/null; then
    echo "    ✗ manifest is not valid JSON: $MANIFEST" >&2
    MANIFEST_OK=false
  else
    echo "    ✓ manifest present and valid"
    MANIFEST_OK=true
  fi
else
  echo "    ✗ no manifest.json" >&2
  MANIFEST_OK=false
fi

# The restore path is destructive: refuse to proceed on a backup that does
# not pass every gate.
if [[ "$CHECKSUM_OK" != true || "$MANIFEST_OK" != true ]]; then
  echo "    ✗ refusing to restore: the backup did not pass verification" >&2
  exit 1
fi

# ── 3. Restore drill (optional) ─────────────────────────────────────────
RESTORE_OK=false
RESTORE_DETAIL=""
if [[ "$VERIFY_ONLY" == 0 && -n "$RESTORE_CONTAINER" ]]; then
  echo "==> Restore drill into throwaway container '$RESTORE_CONTAINER'"
  if docker inspect "$RESTORE_CONTAINER" >/dev/null 2>&1; then
    echo "    container already exists — refusing to overwrite" >&2
    exit 1
  fi
  # Start a disposable instance with its own throwaway data volume.
  docker run -d --name "$RESTORE_CONTAINER" \
    --entrypoint sleep ghcr.io/vectorize-io/hindsight:1.3.0 infinity >/dev/null

  cleanup() {
    docker rm -f "$RESTORE_CONTAINER" >/dev/null 2>&1 || true
  }
  trap cleanup EXIT

  docker cp "$ARTIFACT" "$RESTORE_CONTAINER:/tmp/backup.zip" >/dev/null

  # The upstream restore path TRUNCATEs every table it finds in the backup and
  # then re-inserts rows. It does NOT create the schema: restoring into a
  # fresh instance fails with "relation ... does not exist" unless the target
  # schema was migrated first. Run migrations in the throwaway container
  # before restoring.
  echo "    preparing target schema (migrations)"
  if ! docker exec -i "$RESTORE_CONTAINER" hindsight-admin run-db-migration >/tmp/restore-migration.log 2>&1; then
    echo "    ✗ migration in drill container failed:" >&2
    tail -20 /tmp/restore-migration.log >&2 || true
    RESTORE_DETAIL="migration failed"
    cleanup
    trap - EXIT
    exit 1
  fi

  if docker exec -i "$RESTORE_CONTAINER" hindsight-admin restore /tmp/backup.zip --yes >/tmp/restore.log 2>&1; then
    # Prove the restored database is queryable, not merely "restored".
    # psql is not on PATH in the image, and the embedded pg0 instance
    # does not expose POSTGRES_PASSWORD, so use the absolute path and
    # the pg0 default password.
    ROWS="$(docker exec "$RESTORE_CONTAINER" bash -lc \
      "PGPASSWORD=\${PGPASSWORD:-hindsight} \$(ls /home/hindsight/.pg0/installation/*/bin/psql | sort -V | tail -1) -h 127.0.0.1 -U hindsight -d hindsight -tAc 'select count(*) from banks'" 2>/dev/null | tr -d '[:space:]' || true)"
    if [[ -n "$ROWS" ]]; then
      echo "    ✓ restore succeeded; banks visible in restored DB: $ROWS"
      RESTORE_OK=true
      RESTORE_DETAIL="banks=$ROWS"
    else
      echo "    ⚠ restore reported success but the banks table was not queryable" >&2
      RESTORE_DETAIL="restore ok, verification query failed"
    fi
  else
    echo "    ✗ restore failed:" >&2
    tail -20 /tmp/restore.log >&2 || true
    RESTORE_DETAIL="restore failed"
  fi
  cleanup
  trap - EXIT
fi

# ── 4. Report ──────────────────────────────────────────────────────────
cat > "$REPORT" <<JSON
{
  "report_version": "1.0",
  "artifact": "$(basename "$ARTIFACT")",
  "artifact_path": "$ARTIFACT",
  "verified_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "checksum_ok": $CHECKSUM_OK,
  "manifest_ok": $MANIFEST_OK,
  "restore_verified": $RESTORE_OK,
  "restore_detail": "$RESTORE_DETAIL"
}
JSON
chmod 600 "$REPORT"
echo "==> Report written: $REPORT"

if [[ "$RESTORE_OK" == false && "$VERIFY_ONLY" == 0 && -z "$RESTORE_CONTAINER" ]]; then
  echo "    (no restore drill requested; pass --restore-to-container NAME to prove restore)" >&2
fi
[[ "$CHECKSUM_OK" == true ]]
