#!/usr/bin/env sh
# Idempotent Docker-first Installer for aiagent-md (Linux & WSL2) — D5-A.
#
# Usage:
#   sh deploy/scripts/install.sh [--profile core-2g|standard-4g|expanded-8g] [--dry-run] [--no-start]
#
# Safety invariants:
# - Never overwrites existing secrets, .env, egress.json, or PostgreSQL data.
# - Safe to re-run (idempotent).
# - Never pipes untrusted remote scripts to sh.
set -eu

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/../.." && pwd)"
COMPOSE_DIR="$REPO_ROOT/deploy/compose"
SECRETS_DIR="$COMPOSE_DIR/secrets"

PROFILE="standard-4g"
DRY_RUN=0
NO_START=0
PORT="${AIAGENT_PORT:-8080}"

while [ $# -gt 0 ]; do
  case "$1" in
    --profile) shift; PROFILE="$1" ;;
    --port) shift; PORT="$1" ;;
    --dry-run) DRY_RUN=1 ;;
    --no-start) NO_START=1 ;;
    -h|--help)
      echo "Usage: sh deploy/scripts/install.sh [--profile core-2g|standard-4g|expanded-8g] [--port 8080] [--dry-run] [--no-start]"
      exit 0
      ;;
    *) echo "install.sh: unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

case "$PROFILE" in
  core-2g) OVERLAY="$COMPOSE_DIR/compose.core-2g.yaml" ;;
  standard-4g) OVERLAY="$COMPOSE_DIR/compose.standard-4g.yaml" ;;
  expanded-8g) OVERLAY="$COMPOSE_DIR/compose.expanded-8g.yaml" ;;
  *) echo "install.sh: invalid --profile '$PROFILE' (expected core-2g, standard-4g, or expanded-8g)" >&2; exit 2 ;;
esac

echo "[aiagent-install] repo: $REPO_ROOT"
echo "[aiagent-install] resource profile: $PROFILE ($OVERLAY)"

if ! command -v docker >/dev/null 2>&1; then
  echo "[aiagent-install] ERROR: docker CLI not found. Install Docker Engine + Compose v2 first." >&2
  exit 1
fi
if ! docker compose version >/dev/null 2>&1; then
  echo "[aiagent-install] ERROR: docker compose v2 plugin not available." >&2
  exit 1
fi

echo "[aiagent-install] active docker context: $(docker context show 2>/dev/null || echo default)"

# 1. Secrets (idempotent — never rotate/overwrite existing secret set)
if [ -f "$SECRETS_DIR/migrate_dsn" ]; then
  echo "[aiagent-install] existing secret set detected at $SECRETS_DIR (preserving; not overwriting)"
else
  if [ "$DRY_RUN" = "1" ]; then
    echo "[aiagent-install] [dry-run] would generate secrets in $SECRETS_DIR via deploy/scripts/gen-secrets.sh"
  else
    echo "[aiagent-install] generating initial secrets in $SECRETS_DIR"
    if [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" != "0" ]; then
      sudo sh "$SCRIPT_DIR/gen-secrets.sh"
    else
      sh "$SCRIPT_DIR/gen-secrets.sh"
    fi
  fi
fi

# 2. Egress config (idempotent)
if [ ! -f "$COMPOSE_DIR/egress.json" ]; then
  if [ "$DRY_RUN" = "1" ]; then
    echo "[aiagent-install] [dry-run] would copy $COMPOSE_DIR/egress.json.example -> $COMPOSE_DIR/egress.json"
  else
    cp "$COMPOSE_DIR/egress.json.example" "$COMPOSE_DIR/egress.json"
    echo "[aiagent-install] created $COMPOSE_DIR/egress.json from example"
  fi
else
  echo "[aiagent-install] preserving existing $COMPOSE_DIR/egress.json"
fi

# 2b. Pre-create isolation.json as a regular file so Docker never bind-mounts it as a directory (P1-5)
if [ -d "$COMPOSE_DIR/isolation.json" ]; then
  echo "[aiagent-install] ERROR: $COMPOSE_DIR/isolation.json is a directory. Remove it and re-run." >&2
  exit 1
fi
if [ ! -f "$COMPOSE_DIR/isolation.json" ]; then
  if [ "$DRY_RUN" = "1" ]; then
    echo "[aiagent-install] [dry-run] would pre-create regular file $COMPOSE_DIR/isolation.json"
  else
    printf '{}\n' > "$COMPOSE_DIR/isolation.json"
  fi
fi

# 3. Validate compose configuration
echo "[aiagent-install] validating compose configuration..."
docker compose -f "$COMPOSE_DIR/compose.yaml" -f "$OVERLAY" config --quiet

if [ "$DRY_RUN" = "1" ]; then
  echo "[aiagent-install] [dry-run] validation complete. No containers were started."
  exit 0
fi

if [ "$NO_START" = "1" ]; then
  echo "[aiagent-install] initialization complete (--no-start)."
  exit 0
fi

# 4. Start stack
echo "[aiagent-install] starting Docker Compose stack..."
AIAGENT_PORT="$PORT" docker compose -f "$COMPOSE_DIR/compose.yaml" -f "$OVERLAY" up -d

echo "[aiagent-install] stack started."
echo "[aiagent-install] next steps:"
echo "  1. Populate your LLM API key file (e.g. $SECRETS_DIR/anthropic_api_key)."
echo "  2. Run Docker isolation attestation: deploy/scripts/aiagent-ops docker-attest"
echo "  3. Verify health: curl -sf http://127.0.0.1:${PORT}/readyz"
echo "  4. Access UI/API: http://127.0.0.1:${PORT}"
