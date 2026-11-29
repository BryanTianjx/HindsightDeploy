#!/usr/bin/env bash
# Deploy a Hindsight Compose profile from this repository.
#
# Pipeline (each stage fails closed):
#   1. Preflight          env file, docker, compose version
#   2. Config validation  `docker compose config`
#   3. Image signature    cosign keyless verify (--verify)
#   4. Digest resolution  resolve tag -> immutable sha256 digest
#   5. Backup gate        verify a fresh backup exists (--upgrade)
#   6. Deployment         `docker compose up -d`
#   7. Migration check    upstream run-db-migration
#   8. Health check       API + database
#   9. LLM inference      real completion against the configured provider
#  10. Evidence           write a deployment evidence report
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"

MODE="basic"
VERIFY=0
UPGRADE=0
SKIP_BACKUP_GATE=0
SKIP_LLM_CHECK=0
EVIDENCE_FILE=""
while (($#)); do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || { echo "Missing value for --mode" >&2; exit 2; }
      MODE="$2"; shift 2 ;;
    --verify)      VERIFY=1; shift ;;
    --upgrade)     UPGRADE=1; shift ;;
    --skip-backup-gate) SKIP_BACKUP_GATE=1; shift ;;
    --skip-llm-check)   SKIP_LLM_CHECK=1; shift ;;
    --evidence)    [[ $# -ge 2 ]] || { echo "Missing value for --evidence" >&2; exit 2; }; EVIDENCE_FILE="$2"; shift 2 ;;
    --help|-h)
      echo "Usage: $0 [--mode basic|production] [--verify] [--upgrade]"
      echo "                [--skip-backup-gate] [--skip-llm-check] [--evidence FILE]"
      echo "  --verify           Cosign-verify the Hindsight image (GitHub Actions"
      echo "                     keyless signature from vectorize-io/hindsight)."
      echo "  --upgrade          Require a fresh verified backup before deploying."
      echo "  --skip-backup-gate Bypass the backup gate (NOT recommended)."
      echo "  --skip-llm-check   Skip the live LLM inference check."
      echo "  --evidence FILE    Write a deployment evidence report to FILE."
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

case "$MODE" in
  basic|production) ;;
  *) echo "Invalid mode: $MODE (choose basic or production)" >&2; exit 2 ;;
esac

COMPOSE_DIR="$REPO_ROOT/deploy/compose/$MODE"
COMPOSE_FILE="$COMPOSE_DIR/hindsight.yaml"
ENV_FILE="$COMPOSE_DIR/.env"
REPORT_DIR="${HINDSIGHT_EVIDENCE_DIR:-$HOME/.hindsight/state}"
[[ -f "$COMPOSE_FILE" ]] || { echo "Compose file not found: $COMPOSE_FILE" >&2; exit 1; }
[[ -f "$ENV_FILE" ]] || {
  echo "Missing $ENV_FILE. Copy .env.example to .env and configure required values." >&2
  exit 1
}
chmod 600 "$ENV_FILE"

# ── 1. Preflight ────────────────────────────────────────────────────────
echo "==> [1/10] Preflight"
command -v docker >/dev/null 2>&1 || { echo "Docker is required." >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker daemon is unavailable." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "Docker Compose V2 is required." >&2; exit 1; }
echo "    ✓ docker and compose available"

# ── 2. Configuration validation ─────────────────────────────────────────
echo "==> [2/10] Configuration validation"
cd "$COMPOSE_DIR"
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" config >/dev/null
echo "    ✓ compose configuration valid"

# ── 3/4. Image digest resolution and signature verification ─────────────
HINDSIGHT_IMAGE_REPOSITORY="${HINDSIGHT_IMAGE_REPOSITORY:-ghcr.io/vectorize-io/hindsight}"
HINDSIGHT_IMAGE_REFERENCE_TAG="$(grep -E '^HINDSIGHT_IMAGE_TAG=' "$ENV_FILE" 2>/dev/null | cut -d= -f2- || true)"
[[ -n "$HINDSIGHT_IMAGE_REFERENCE_TAG" ]] || {
  echo "HINDSIGHT_IMAGE_TAG is missing from $ENV_FILE; refusing to deploy an unreviewed image." >&2
  exit 1
}
RESOLVED_DIGEST=""
RESOLVED_IMAGE=""

# Resolve the digest FIRST, then verify the signature against that immutable
# reference. Verifying the tag first would leave a window in which the tag
# could be re-pointed at different content between verification and pull
# (DEP-04): the signature must cover exactly what gets deployed.
echo "==> [3/10] Digest resolution"
docker pull --quiet "${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" >/dev/null \
  || { echo "Failed to resolve image ${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG} from the registry." >&2; exit 1; }
REPO_DIGEST="$(docker image inspect --format '{{index .RepoDigests 0}}' \
  "${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" 2>/dev/null || true)"
if [[ -z "$REPO_DIGEST" || "$REPO_DIGEST" != *@sha256:* ]]; then
  echo "Could not resolve an immutable digest for ${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" >&2
  exit 1
fi
RESOLVED_DIGEST="${REPO_DIGEST#*@}"
RESOLVED_IMAGE="$REPO_DIGEST"
echo "    ✓ resolved digest: $RESOLVED_DIGEST"

echo "==> [4/10] Image signature verification"
if [[ "$VERIFY" == 1 ]]; then
  command -v cosign >/dev/null 2>&1 || {
    echo "--verify requires cosign. Install: https://github.com/sigstore/cosign/releases" >&2
    exit 1
  }
  echo "    verifying $RESOLVED_IMAGE"
  cosign verify "$RESOLVED_IMAGE" \
    --certificate-identity-regexp '^https://github\.com/vectorize-io/hindsight/' \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com >/dev/null \
    || { echo "Cosign verification FAILED for $RESOLVED_IMAGE; aborting deploy." >&2; exit 1; }
  echo "    ✓ cosign verification PASSED (signature covers the deployed digest)"
else
  echo "    skipped (pass --verify to enable)"
fi

# Pin the deployment to the digest: the tag can never shift under us, and the
# signature we verified above applies to exactly this content.
export HINDSIGHT_IMAGE="$RESOLVED_IMAGE"

# ── 5. Backup gate ──────────────────────────────────────────────────────
echo "==> [5/10] Backup gate"
if [[ "$UPGRADE" == 1 && "$SKIP_BACKUP_GATE" == 0 ]]; then
  BACKUP_SCRIPT="$REPO_ROOT/toolkit/scripts/hindsight_backup_cron.sh"
  if [[ ! -x "$BACKUP_SCRIPT" ]]; then
    echo "    backup script missing or not executable: $BACKUP_SCRIPT" >&2
    exit 1
  fi
  "$BACKUP_SCRIPT" --mode "$MODE"
  echo "    ✓ fresh backup created"
elif [[ "$SKIP_BACKUP_GATE" == 1 && "$UPGRADE" == 1 ]]; then
  echo "    ⚠ skipped by --skip-backup-gate"
else
  echo "    not required (use --upgrade to enforce)"
fi

# ── 6. Deployment ───────────────────────────────────────────────────────
echo "==> [6/10] Deployment"
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps

# ── 7. Migration check ──────────────────────────────────────────────────
echo "==> [7/10] Database migration check"
APP_CONTAINER="hindsight-app"
[[ "$MODE" == "production" ]] && APP_CONTAINER="hindsight-prod-app"
if docker exec -i "$APP_CONTAINER" hindsight-admin run-db-migration >/tmp/hs-migration.log 2>&1; then
  echo "    ✓ migrations up to date"
  MIGRATION_STATUS="ok"
else
  echo "    ✗ migration failed:" >&2
  tail -20 /tmp/hs-migration.log >&2 || true
  MIGRATION_STATUS="failed"
fi

# ── 8. Health check ─────────────────────────────────────────────────────
echo "==> [8/10] Health check"
API_PORT=8888
[[ "$MODE" == "production" ]] && API_PORT=8889
HEALTH_OK=0
for _ in $(seq 1 30); do
  if curl -fsS --max-time 5 "http://127.0.0.1:${API_PORT}/health" >/tmp/hs-health.json 2>/dev/null; then
    HEALTH_OK=1; break
  fi
  sleep 2
done
if [[ "$HEALTH_OK" == 1 ]]; then
  DB_STATE="$(python3 -c "
import json,sys
try:
    print(json.load(open('/tmp/hs-health.json')).get('database','unknown'))
except Exception:
    print('unknown')
" 2>/dev/null || echo unknown)"
  echo "    ✓ API healthy (database=$DB_STATE)"
else
  echo "    ✗ API did not become healthy in time" >&2
fi

# ── 9. LLM inference check ─────────────────────────────────────────────
echo "==> [9/10] LLM inference check"
LLM_STATUS="skipped"
if [[ "$SKIP_LLM_CHECK" == 1 ]]; then
  echo "    skipped by --skip-llm-check"
else
  # A healthy API says nothing about the inference path: the container can be
  # healthy while its LLM provider is unreachable. Ask the provider directly.
  if docker exec -i "$APP_CONTAINER" python3 - <<'PY' >/tmp/hs-llm.log 2>&1
import os, urllib.request, json
base = os.environ.get("HINDSIGHT_API_LLM_BASE_URL", "").rstrip("/")
key  = os.environ.get("HINDSIGHT_API_LLM_API_KEY", "")
model= os.environ.get("HINDSIGHT_API_LLM_MODEL", "")
if not base:
    print("NO_BASE_URL"); raise SystemExit(2)
req = urllib.request.Request(base + "/chat/completions",
    data=json.dumps({"model": model, "messages":[{"role":"user","content":"ping"}], "max_tokens":5}).encode(),
    headers={"Content-Type":"application/json", "Authorization": f"Bearer {key}"}, method="POST")
with urllib.request.urlopen(req, timeout=60) as r:
    body = json.loads(r.read().decode())
print("OK", body.get("model",""), len(body.get("choices",[])))
PY
  then
    echo "    ✓ LLM inference OK ($(cat /tmp/hs-llm.log))"
    LLM_STATUS="ok"
  else
    echo "    ✗ LLM inference failed:" >&2
    tail -5 /tmp/hs-llm.log >&2 || true
    LLM_STATUS="failed"
  fi
fi

# ── 10. Deployment evidence ─────────────────────────────────────────────
echo "==> [10/10] Deployment evidence"
mkdir -p "$REPORT_DIR"
EVIDENCE_FILE="${EVIDENCE_FILE:-$REPORT_DIR/deployment-evidence-$(date -u +%Y%m%dT%H%M%SZ).json}"
cat > "$EVIDENCE_FILE" <<JSON
{
  "evidence_version": "1.0",
  "generated_at": "$(date -u +%Y-%m-%dT%H:%M:%SZ)",
  "deployment_mode": "$MODE",
  "image_repository": "$HINDSIGHT_IMAGE_REPOSITORY",
  "image_tag": "$HINDSIGHT_IMAGE_REFERENCE_TAG",
  "image_digest": "$RESOLVED_DIGEST",
  "deployed_image": "$RESOLVED_IMAGE",
  "signature_verified": $([[ "$VERIFY" == 1 ]] && echo true || echo false),
  "backup_gate": $([[ "$UPGRADE" == 1 && "$SKIP_BACKUP_GATE" == 0 ]] && echo true || echo false),
  "migration_status": "$MIGRATION_STATUS",
  "api_healthy": $([[ "$HEALTH_OK" == 1 ]] && echo true || echo false),
  "llm_inference": "$LLM_STATUS"
}
JSON
chmod 600 "$EVIDENCE_FILE"
echo "    ✓ evidence: $EVIDENCE_FILE"

echo
echo "Deployment finished for profile: $MODE"
echo "  image   : $RESOLVED_IMAGE"
echo "  evidence: $EVIDENCE_FILE"
if [[ "$HEALTH_OK" != 1 || "$LLM_STATUS" == "failed" || "$MIGRATION_STATUS" == "failed" ]]; then
  echo "  ⚠ one or more post-deployment checks failed — review the evidence file" >&2
  exit 1
fi
