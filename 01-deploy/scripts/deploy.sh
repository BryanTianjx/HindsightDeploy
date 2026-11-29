#!/usr/bin/env bash
# Deploy a Hindsight Compose profile from this repository.
set -Eeuo pipefail

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd -- "$SCRIPT_DIR/../.." && pwd)"
MODE="basic"
VERIFY=0
while (($#)); do
  case "$1" in
    --mode)
      [[ $# -ge 2 ]] || { echo "Missing value for --mode" >&2; exit 2; }
      MODE="$2"; shift 2 ;;
    --verify)
      VERIFY=1; shift ;;
    --help|-h)
      echo "Usage: $0 [--mode basic|production] [--verify]"
      echo "  --verify  Cosign-verify the Hindsight image (GitHub Actions"
      echo "            keyless signature from vectorize-io/hindsight) before deploying."
      exit 0 ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
done

case "$MODE" in
  basic|production) ;;
  *) echo "Invalid mode: $MODE (choose basic or production)" >&2; exit 2 ;;
esac

COMPOSE_DIR="$REPO_ROOT/01-deploy/compose/$MODE"
COMPOSE_FILE="$COMPOSE_DIR/hindsight.yaml"
ENV_FILE="$COMPOSE_DIR/.env"
[[ -f "$COMPOSE_FILE" ]] || { echo "Compose file not found: $COMPOSE_FILE" >&2; exit 1; }
[[ -f "$ENV_FILE" ]] || {
  echo "Missing $ENV_FILE. Copy .env.example to .env and configure required values." >&2
  exit 1
}
chmod 600 "$ENV_FILE"
command -v docker >/dev/null 2>&1 || { echo "Docker is required." >&2; exit 1; }
docker info >/dev/null 2>&1 || { echo "Docker daemon is unavailable." >&2; exit 1; }
docker compose version >/dev/null 2>&1 || { echo "Docker Compose V2 is required." >&2; exit 1; }

cd "$COMPOSE_DIR"
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" config >/dev/null

if [[ "$VERIFY" == 1 ]]; then
  command -v cosign >/dev/null 2>&1 || {
    echo "--verify requires cosign. Install: https://github.com/sigstore/cosign/releases" >&2
    exit 1
  }
  HINDSIGHT_IMAGE_REPOSITORY="${HINDSIGHT_IMAGE_REPOSITORY:-ghcr.io/vectorize-io/hindsight}"
  HINDSIGHT_IMAGE_REFERENCE_TAG="$(
    grep -E '^HINDSIGHT_IMAGE_TAG=' "$ENV_FILE" 2>/dev/null | cut -d= -f2-
  )"
  HINDSIGHT_IMAGE_REFERENCE_TAG="${HINDSIGHT_IMAGE_REFERENCE_TAG:-latest}"
  echo "Verifying image with cosign: ${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}"
  cosign verify "${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" \
    --certificate-identity-regexp '^https://github\.com/vectorize-io/hindsight/' \
    --certificate-oidc-issuer https://token.actions.githubusercontent.com >/dev/null \
    || { echo "Cosign verification FAILED for ${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}; aborting deploy." >&2; exit 1; }
  docker pull --quiet "${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" >/dev/null \
    || { echo "Failed to resolve image ${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG} from the registry." >&2; exit 1; }
  COSIGN_DIGEST="$(docker image inspect --format '{{index .RepoDigests 0}}' "${HINDSIGHT_IMAGE_REPOSITORY}:${HINDSIGHT_IMAGE_REFERENCE_TAG}" 2>/dev/null || true)"
  echo "Cosign verification PASSED (signature by vectorize-io/hindsight GitHub Actions release workflow).${COSIGN_DIGEST:+ Pulled digest: ${COSIGN_DIGEST}}"
fi

docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" up -d
docker compose --env-file "$ENV_FILE" -f "$COMPOSE_FILE" ps
echo "Deployment requested for profile: $MODE"
echo "API endpoint: use the host port declared in $COMPOSE_FILE"
