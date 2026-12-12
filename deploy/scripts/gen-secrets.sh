#!/usr/bin/env sh
# Generate all Compose secrets into deploy/compose/secrets. Never commit this directory.
#
# Upgrade-safe & idempotent (R1-03, R2-05):
# - Checks EACH secret file individually and generates ONLY missing files.
# - NEVER overwrites or rotates any existing secret file (preserved byte-for-byte).
# - Supports non-root execution cleanly on Linux/macOS/WSL2 without requiring sudo
#   (creates files with 0600/0640 owned by the current user; never world-readable 0644).
# - When running as root on Linux, sets ownership to root:${AIAGENT_SERVICE_GID:-10001}
#   and mode 0440 so services running as uid/gid 10001 can read them via group.
# - Safe to re-run when upgrading from an older install that lacked newer keys
#   (e.g. `attestation_hmac_key`), even if existing files are root-owned 0440.
set -eu
SERVICE_GID=${AIAGENT_SERVICE_GID:-10001}
REQUIRE_ROOT=${AIAGENT_GEN_SECRETS_REQUIRE_ROOT:-0}
GROUP_READABLE=${AIAGENT_GEN_SECRETS_GROUP_READABLE:-0}

if [ "$(uname -s)" = "Linux" ] && [ "$(id -u)" != "0" ] && [ "$REQUIRE_ROOT" = "1" ]; then
  echo "gen-secrets: AIAGENT_GEN_SECRETS_REQUIRE_ROOT=1 requires root (sudo) so secrets can be owned by root:$SERVICE_GID with mode 0440" >&2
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
  # /dev/urandom shim, so validate its output and fall back to OS-backed Python or openssl.
  value=""
  if [ -r /dev/urandom ]; then
    value=$(od -An -tx1 -N32 /dev/urandom 2>/dev/null | tr -d ' \n' || true)
  fi
  if ! valid_hex "$value" && command -v openssl >/dev/null 2>&1; then
    value=$(openssl rand -hex 32 2>/dev/null | tr -d ' \n' || true)
  fi
  if ! valid_hex "$value"; then
    if command -v python3 >/dev/null 2>&1 && python3 -c 'import secrets' >/dev/null 2>&1; then
      value=$(python3 -c 'import secrets; print(secrets.token_hex(32))')
    elif command -v python >/dev/null 2>&1 && python -c 'import secrets' >/dev/null 2>&1; then
      value=$(python -c 'import secrets; print(secrets.token_hex(32))')
    else
      echo "gen-secrets: no cryptographically secure random source available (install python3 or openssl)" >&2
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
NEW_FILES=""

record_new() {
  if [ -z "$NEW_FILES" ]; then
    NEW_FILES="$1"
  else
    NEW_FILES="$NEW_FILES
$1"
  fi
}

write_secret_file() {
  target="$D/$1"
  if [ ! -w "$D" ]; then
    echo "gen-secrets: cannot create missing secret '$1' in non-writable directory '$D' (run with matching owner or sudo)" >&2
    exit 1
  fi
  printf '%s' "$2" > "$target"
  CREATED=$((CREATED + 1))
  record_new "$target"
}

read_existing_or_fail() {
  target="$D/$1"
  if [ ! -r "$target" ]; then
    echo "gen-secrets: existing secret '$target' is not readable by current user (needed to derive missing coupled secret); run with matching privileges" >&2
    exit 1
  fi
  cat "$target"
}

w_if_missing() {
  target="$D/$1"
  if [ -f "$target" ]; then
    PRESERVED=$((PRESERVED + 1))
    return 0
  fi
  write_secret_file "$1" "$2"
}

# 1. PostgreSQL superuser & migrate DSN
if [ -f "$D/pg_superuser_password" ]; then
  PRESERVED=$((PRESERVED + 1))
  if [ -f "$D/migrate_dsn" ]; then
    PRESERVED=$((PRESERVED + 1))
  else
    PG=$(read_existing_or_fail pg_superuser_password)
    write_secret_file migrate_dsn "postgresql://postgres:$PG@postgres:5432/aiagent"
  fi
else
  PG=$(r)
  write_secret_file pg_superuser_password "$PG"
  w_if_missing migrate_dsn "postgresql://postgres:$PG@postgres:5432/aiagent"
fi

# 2. Per-role PostgreSQL login DSNs & login_passwords.env
if [ ! -f "$D/login_passwords.env" ]; then
  write_secret_file login_passwords.env ""
else
  PRESERVED=$((PRESERVED + 1))
fi
for role in api runtime checkpointer model_gateway tool_gateway relay sentinel ops; do
  U=$(echo "$role" | tr a-z A-Z)
  if [ -f "$D/${role}_dsn" ]; then
    PRESERVED=$((PRESERVED + 1))
  else
    p=$(r)
    write_secret_file "${role}_dsn" "postgresql://aiagent_login_${role}:$p@postgres:5432/aiagent"
    if [ -w "$D/login_passwords.env" ]; then
      if ! grep -q "^AIAGENT_LOGIN_${U}_PASSWORD=" "$D/login_passwords.env" 2>/dev/null; then
        echo "AIAGENT_LOGIN_${U}_PASSWORD=$p" >> "$D/login_passwords.env"
      fi
    fi
  fi
done

# 3. Coupled RPC keys (preserve existing client keys & aggregate key maps without reading root-owned files unless needed)
if [ -f "$D/runtime_model_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file runtime_model_rpc_key "$(r)"
fi
if [ -f "$D/api_model_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file api_model_rpc_key "$(r)"
fi
if [ -f "$D/model_gateway_rpc_keys" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  RM=$(read_existing_or_fail runtime_model_rpc_key)
  API_MODEL=$(read_existing_or_fail api_model_rpc_key)
  write_secret_file model_gateway_rpc_keys "runtime=$RM,api=$API_MODEL"
fi

if [ -f "$D/runtime_tool_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file runtime_tool_rpc_key "$(r)"
fi
if [ -f "$D/api_tool_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file api_tool_rpc_key "$(r)"
fi
if [ -f "$D/tool_gateway_rpc_keys" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  RT=$(read_existing_or_fail runtime_tool_rpc_key)
  API_TOOL=$(read_existing_or_fail api_tool_rpc_key)
  OPS=$(r)
  write_secret_file tool_gateway_rpc_keys "runtime=$RT,ops=$OPS,api=$API_TOOL"
fi

if [ -f "$D/tool_sentinel_client_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file tool_sentinel_client_key "$(r)"
fi
if [ -f "$D/api_sentinel_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file api_sentinel_rpc_key "$(r)"
fi
if [ -f "$D/sentinel_rpc_keys" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  TS=$(read_existing_or_fail tool_sentinel_client_key)
  API_SENTINEL=$(read_existing_or_fail api_sentinel_rpc_key)
  write_secret_file sentinel_rpc_keys "tool_gateway=$TS,api=$API_SENTINEL"
fi

# 3b. Device Gateway caller-scoped RPC keys & Ed25519 control signing key (R11-02)
if [ -f "$D/api_device_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file api_device_rpc_key "$(r)"
fi
if [ -f "$D/tool_device_rpc_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file tool_device_rpc_key "$(r)"
fi
if [ -f "$D/device_gateway_rpc_keys" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  TG_DEV=$(read_existing_or_fail tool_device_rpc_key)
  API_DEV=$(read_existing_or_fail api_device_rpc_key)
  write_secret_file device_gateway_rpc_keys "tool_gateway=$TG_DEV,api=$API_DEV"
fi
if [ -f "$D/device_control_signing_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file device_control_signing_key "$(r)"
fi

if [ -f "$D/egress_model_token" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  write_secret_file egress_model_token "$(r)"
fi
if [ -f "$D/egress_static_tokens" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  EM=$(read_existing_or_fail egress_model_token)
  write_secret_file egress_static_tokens "model_gateway=$EM"
fi

# 4. Keyrings & standalone keys
if [ ! -f "$D/context_artifact_keys" ]; then
  CONTEXT_KEY=$(r)
  write_secret_file context_artifact_keys "{\"active\":\"context-1\",\"keys\":{\"context-1\":\"$CONTEXT_KEY\"}}"
else
  PRESERVED=$((PRESERVED + 1))
fi
if [ ! -f "$D/browser_storage_keys" ]; then
  BROWSER_KEY=$(r)
  write_secret_file browser_storage_keys "{\"active\":\"browser-1\",\"keys\":{\"browser-1\":\"$BROWSER_KEY\"}}"
else
  PRESERVED=$((PRESERVED + 1))
fi
if [ ! -f "$D/notification_secret_keys" ]; then
  NOTIFY_KEY=$(r)
  write_secret_file notification_secret_keys "{\"active\":\"notify-1\",\"keys\":{\"notify-1\":\"$NOTIFY_KEY\"}}"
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
    write_secret_file "$key_name" "$(r)"
  fi
done

w_if_missing github_binding_tokens "{}"
w_if_missing anthropic_api_key ""
w_if_missing openai_api_key ""
w_if_missing gemini_api_key ""
w_if_missing openai_compat_api_key ""

# 4b. Ed25519 attestation signing/verification keypair (R3-02 key separation)
# - attestation_signing_key: private PEM, 0600 operator-only (NEVER mounted into any container)
# - attestation_verify_key:  public PEM, readable by service GID 10001 (0440 or POSIX ACL)
gen_ed25519_pair() {
  priv_out="$1"
  pub_out="$2"
  if command -v openssl >/dev/null 2>&1; then
    if openssl genpkey -algorithm ED25519 -out "$priv_out" >/dev/null 2>&1        && openssl pkey -in "$priv_out" -pubout -out "$pub_out" >/dev/null 2>&1; then
      return 0
    fi
    rm -f "$priv_out" "$pub_out"
  fi
  py_bin=""
  if command -v python3 >/dev/null 2>&1; then
    py_bin="python3"
  elif command -v python >/dev/null 2>&1; then
    py_bin="python"
  fi
  if [ -n "$py_bin" ]; then
    "$py_bin" - "$priv_out" "$pub_out" <<'PYEOF'
import sys
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

priv = Ed25519PrivateKey.generate()
priv_pem = priv.private_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PrivateFormat.PKCS8,
    encryption_algorithm=serialization.NoEncryption(),
)
pub_pem = priv.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
Path(sys.argv[1]).write_bytes(priv_pem)
Path(sys.argv[2]).write_bytes(pub_pem)
PYEOF
    return 0
  fi
  echo "gen-secrets: unable to generate Ed25519 keypair (install openssl or python3 with cryptography)" >&2
  exit 1
}

derive_ed25519_pub() {
  priv_in="$1"
  pub_out="$2"
  if command -v openssl >/dev/null 2>&1; then
    if openssl pkey -in "$priv_in" -pubout -out "$pub_out" >/dev/null 2>&1; then
      return 0
    fi
    rm -f "$pub_out"
  fi
  py_bin=""
  if command -v python3 >/dev/null 2>&1; then
    py_bin="python3"
  elif command -v python >/dev/null 2>&1; then
    py_bin="python"
  fi
  if [ -n "$py_bin" ]; then
    "$py_bin" - "$priv_in" "$pub_out" <<'PYEOF'
import sys
from pathlib import Path
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import load_pem_private_key

priv = load_pem_private_key(Path(sys.argv[1]).read_bytes(), password=None)
pub_pem = priv.public_key().public_bytes(
    encoding=serialization.Encoding.PEM,
    format=serialization.PublicFormat.SubjectPublicKeyInfo,
)
Path(sys.argv[2]).write_bytes(pub_pem)
PYEOF
    return 0
  fi
  echo "gen-secrets: unable to derive Ed25519 public key (install openssl or python3 with cryptography)" >&2
  exit 1
}

if [ -f "$D/attestation_signing_key" ] && [ -f "$D/attestation_verify_key" ]; then
  PRESERVED=$((PRESERVED + 2))
elif [ -f "$D/attestation_signing_key" ] && [ ! -f "$D/attestation_verify_key" ]; then
  PRESERVED=$((PRESERVED + 1))
  if [ ! -r "$D/attestation_signing_key" ]; then
    echo "gen-secrets: existing secret '$D/attestation_signing_key' is not readable (needed to derive attestation_verify_key)" >&2
    exit 1
  fi
  derive_ed25519_pub "$D/attestation_signing_key" "$D/attestation_verify_key"
  CREATED=$((CREATED + 1))
  record_new "$D/attestation_verify_key"
elif [ ! -f "$D/attestation_signing_key" ] && [ -f "$D/attestation_verify_key" ]; then
  PRESERVED=$((PRESERVED + 1))
else
  if [ ! -w "$D" ]; then
    echo "gen-secrets: cannot create missing Ed25519 attestation keys in non-writable directory '$D'" >&2
    exit 1
  fi
  gen_ed25519_pair "$D/attestation_signing_key" "$D/attestation_verify_key"
  CREATED=$((CREATED + 2))
  record_new "$D/attestation_signing_key"
  record_new "$D/attestation_verify_key"
fi

# 5. Enforce least-privilege permissions (never world-readable 0644)
if [ "$(id -u)" = "0" ]; then
  chown 0:"$SERVICE_GID" "$D"/*
  chmod 0440 "$D"/*
  if [ -f "$D/attestation_signing_key" ]; then
    chown 0:0 "$D/attestation_signing_key"
    chmod 0600 "$D/attestation_signing_key"
  fi
  if [ -f "$D/cloudflared_tunnel_token" ]; then
    chown 0:65532 "$D/cloudflared_tunnel_token"
    chmod 0440 "$D/cloudflared_tunnel_token"
  fi
  chown 0:"$SERVICE_GID" "$D"
  chmod 0755 "$D"  # traversable for the compose client; the files themselves are 0440
else
  NON_ROOT_MODE=0600
  if [ "$GROUP_READABLE" = "1" ]; then
    NON_ROOT_MODE=0640
  fi
  for f in "$D"/*; do
    if [ -f "$f" ] && [ -O "$f" ]; then
      if [ "$(basename "$f")" = "attestation_signing_key" ]; then
        chmod 0600 "$f" 2>/dev/null || true
      else
        chmod "$NON_ROOT_MODE" "$f" 2>/dev/null || true
      fi
    fi
  done
  if [ -O "$D" ]; then
    chmod 0750 "$D" 2>/dev/null || chmod 0700 "$D" 2>/dev/null || true
  fi
  # On native Linux rootful Docker, containers run as UID 10001 (control plane) or UID 0 without CAP_DAC_OVERRIDE (cell).
  # Grant read-only POSIX ACLs strictly to UID 0 and UID/GID $SERVICE_GID while keeping other=--- (0) so non-root
  # installs work without sudo AND untrusted sandbox UID 10002 / other host users remain denied.
  # Operator-only attestation_signing_key stays strictly 0600 (no service GID 10001 read ACL).
  if [ "$(uname -s)" = "Linux" ] && command -v setfacl >/dev/null 2>&1; then
    if [ -O "$D" ]; then
      setfacl -m "u:0:rx,u:${SERVICE_GID}:rx,g:${SERVICE_GID}:rx,o::---" "$D" 2>/dev/null || true
    fi
    for f in "$D"/*; do
      if [ -f "$f" ] && [ -O "$f" ]; then
        if [ "$(basename "$f")" = "attestation_signing_key" ]; then
          setfacl -b "$f" 2>/dev/null || true
          chmod 0600 "$f" 2>/dev/null || true
        elif [ "$(basename "$f")" = "cloudflared_tunnel_token" ]; then
          setfacl -m "u:0:r,u:65532:r,g:65532:r,o::---" "$f" 2>/dev/null || true
          if [ -O "$D" ]; then
            setfacl -m "u:65532:rx,g:65532:rx" "$D" 2>/dev/null || true
          fi
        else
          setfacl -m "u:0:r,u:${SERVICE_GID}:r,g:${SERVICE_GID}:r,o::---" "$f" 2>/dev/null || true
        fi
      fi
    done
  fi
fi

echo "secrets ready in $D (created=$CREATED, preserved=$PRESERVED; populate provider key file(s) such as anthropic_api_key/openai_api_key before production start)"
