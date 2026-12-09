#!/usr/bin/env sh
# Generate all Compose secrets into deploy/compose/secrets. Never commit this directory.
#
# Upgrade-safe & idempotent (R1-03):
# - Checks EACH secret file individually and generates ONLY missing files.
# - NEVER overwrites or rotates any existing secret file (preserved byte-for-byte).
# - Safe to re-run when upgrading from an older install that lacked newer keys
#   (e.g. `attestation_hmac_key`).
#
# Compose bind-mounts file secrets with their HOST owner and mode, and the services run as uid/gid 10001 (the cell
# supervisor as root with all capabilities dropped, i.e. without CAP_DAC_OVERRIDE). On Linux the files are therefore
# handed to root:10001 with mode 0440: services read them via their group, root-owned readers as owner, nobody else.
# This needs root on Linux (`sudo sh deploy/scripts/gen-secrets.sh`). Docker Desktop (macOS/Windows) does not map
# host permissions into bind mounts, so there the files stay private to the invoking user.
set -eu
SERVICE_GID=${AIAGENT_SERVICE_GID:-10001}
if [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" != "0" ] && [ "${AIAGENT_GEN_SECRETS_ALLOW_NON_ROOT:-0}" != "1" ]; then
  echo "gen-secrets: run as root on Linux (sudo) so secrets can be owned by root:$SERVICE_GID with mode 0440" >&2
  exit 1
fi
D="${AIAGENT_SECRETS_DIR:-$(dirname "$0")/../compose/secrets}"
mkdir -p "$D"
umask 077

valid_hex() {
  case "$1" in
    ''|*[!0-9a-f]*) return 1 ;;
  esac
  [ "${#1}" -eq 64 ]
}

r() {
  # POSIX deployments use /dev/urandom. Windows Git Bash can expose a dangling
  # /dev/urandom shim, so validate its output and fall back to OS-backed Python.
  value=""
  if [ -r /dev/urandom ]; then
    value=$(od -An -tx1 -N32 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
  fi
  if ! valid_hex "$value"; then
    if command -v python >/dev/null 2>&1 && python -c 'import secrets' >/dev/null 2>&1; then
      value=$(python -c 'import secrets; print(secrets.token_hex(32))')
    elif command -v python3 >/dev/null 2>&1 && python3 -c 'import secrets' >/dev/null 2>&1; then
      value=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    else
      echo "gen-secrets: no cryptographically secure random source available" >&2
      exit 1
    fi
  fi
  if ! valid_hex "$value"; then
    echo "gen-secrets: entropy source returned invalid hex" >&2
    exit 1
  fi
  printf '%s' "$value"
}

CREATED=0
PRESERVED=0

w_if_missing() {
  target="$D/$1"
  if [ -f "$target" ]; then
    PRESERVED=$((PRESERVED + 1))
    return 0
  fi
  printf '%s' "$2" > "$target"
  CREATED=$((CREATED + 1))
}

# 1. PostgreSQL superuser & migrate DSN
if [ -f "$D/pg_superuser_password" ]; then
  PG=$(cat "$D/pg_superuser_password")
  PRESERVED=$((PRESERVED + 1))
else
  PG=$(r)
  printf '%s' "$PG" > "$D/pg_superuser_password"
  CREATED=$((CREATED + 1))
fi
w_if_missing migrate_dsn "postgresql://postgres:$PG@postgres:5432/aiagent"

# 2. Per-role PostgreSQL login DSNs & login_passwords.env
if [ ! -f "$D/login_passwords.env" ]; then
  : > "$D/login_passwords.env"
  CREATED=$((CREATED + 1))
else
  PRESERVED=$((PRESERVED + 1))
fi
for role in api runtime checkpointer model_gateway tool_gateway relay sentinel ops; do
  U=$(echo "$role" | tr a-z A-Z)
  if [ -f "$D/${role}_dsn" ]; then
    PRESERVED=$((PRESERVED + 1))
  else
    p=$(r)
    printf '%s' "postgresql://aiagent_login_${role}:$p@postgres:5432/aiagent" > "$D/${role}_dsn"
    CREATED=$((CREATED + 1))
    if ! grep -q "^AIAGENT_LOGIN_${U}_PASSWORD=" "$D/login_passwords.env" 2>/dev/null; then
      echo "AIAGENT_LOGIN_${U}_PASSWORD=$p" >> "$D/login_passwords.env"
    fi
  fi
done

# 3. Coupled RPC keys (preserve existing client keys & aggregate key maps)
if [ -f "$D/runtime_model_rpc_key" ]; then
  RM=$(cat "$D/runtime_model_rpc_key"); PRESERVED=$((PRESERVED + 1))
else
  RM=$(r); printf '%s' "$RM" > "$D/runtime_model_rpc_key"; CREATED=$((CREATED + 1))
fi
if [ -f "$D/api_model_rpc_key" ]; then
  API_MODEL=$(cat "$D/api_model_rpc_key"); PRESERVED=$((PRESERVED + 1))
else
  API_MODEL=$(r); printf '%s' "$API_MODEL" > "$D/api_model_rpc_key"; CREATED=$((CREATED + 1))
fi
w_if_missing model_gateway_rpc_keys "runtime=$RM,api=$API_MODEL"

if [ -f "$D/runtime_tool_rpc_key" ]; then
  RT=$(cat "$D/runtime_tool_rpc_key"); PRESERVED=$((PRESERVED + 1))
else
  RT=$(r); printf '%s' "$RT" > "$D/runtime_tool_rpc_key"; CREATED=$((CREATED + 1))
fi
if [ -f "$D/api_tool_rpc_key" ]; then
  API_TOOL=$(cat "$D/api_tool_rpc_key"); PRESERVED=$((PRESERVED + 1))
else
  API_TOOL=$(r); printf '%s' "$API_TOOL" > "$D/api_tool_rpc_key"; CREATED=$((CREATED + 1))
fi
if [ ! -f "$D/tool_gateway_rpc_keys" ]; then
  OPS=$(r)
  w_if_missing tool_gateway_rpc_keys "runtime=$RT,ops=$OPS,api=$API_TOOL"
else
  PRESERVED=$((PRESERVED + 1))
fi

if [ -f "$D/tool_sentinel_client_key" ]; then
  TS=$(cat "$D/tool_sentinel_client_key"); PRESERVED=$((PRESERVED + 1))
else
  TS=$(r); printf '%s' "$TS" > "$D/tool_sentinel_client_key"; CREATED=$((CREATED + 1))
fi
if [ -f "$D/api_sentinel_rpc_key" ]; then
  API_SENTINEL=$(cat "$D/api_sentinel_rpc_key"); PRESERVED=$((PRESERVED + 1))
else
  API_SENTINEL=$(r); printf '%s' "$API_SENTINEL" > "$D/api_sentinel_rpc_key"; CREATED=$((CREATED + 1))
fi
w_if_missing sentinel_rpc_keys "tool_gateway=$TS,api=$API_SENTINEL"

if [ -f "$D/egress_model_token" ]; then
  EM=$(cat "$D/egress_model_token"); PRESERVED=$((PRESERVED + 1))
else
  EM=$(r); printf '%s' "$EM" > "$D/egress_model_token"; CREATED=$((CREATED + 1))
fi
w_if_missing egress_static_tokens "model_gateway=$EM"

# 4. Keyrings & standalone keys
if [ ! -f "$D/context_artifact_keys" ]; then
  CONTEXT_KEY=$(r)
  w_if_missing context_artifact_keys "{\"active\":\"context-1\",\"keys\":{\"context-1\":\"$CONTEXT_KEY\"}}"
else
  PRESERVED=$((PRESERVED + 1))
fi
if [ ! -f "$D/browser_storage_keys" ]; then
  BROWSER_KEY=$(r)
  w_if_missing browser_storage_keys "{\"active\":\"browser-1\",\"keys\":{\"browser-1\":\"$BROWSER_KEY\"}}"
else
  PRESERVED=$((PRESERVED + 1))
fi
if [ ! -f "$D/notification_secret_keys" ]; then
  NOTIFY_KEY=$(r)
  w_if_missing notification_secret_keys "{\"active\":\"notify-1\",\"keys\":{\"notify-1\":\"$NOTIFY_KEY\"}}"
else
  PRESERVED=$((PRESERVED + 1))
fi

for key_name in \
  memory_tombstone_hmac_key \
  sentinel_permit_key \
  sandbox_rpc_key \
  sandbox_grant_key \
  receiver_token \
  preview_capability_key \
  preview_attestation_key \
  attestation_hmac_key; do
  if [ -f "$D/$key_name" ]; then
    PRESERVED=$((PRESERVED + 1))
  else
    printf '%s' "$(r)" > "$D/$key_name"
    CREATED=$((CREATED + 1))
  fi
done

w_if_missing github_binding_tokens "{}"
w_if_missing anthropic_api_key ""
w_if_missing openai_api_key ""
w_if_missing gemini_api_key ""
w_if_missing openai_compat_api_key ""

if [ "$(id -u)" = "0" ]; then
  chown 0:"$SERVICE_GID" "$D"/*
  chmod 0440 "$D"/*
  chown 0:"$SERVICE_GID" "$D"
  chmod 0755 "$D"  # traversable for the compose client; the files themselves are 0440
fi
echo "secrets ready in $D (created=$CREATED, preserved=$PRESERVED; populate provider key file(s) such as anthropic_api_key/openai_api_key before production start)"
