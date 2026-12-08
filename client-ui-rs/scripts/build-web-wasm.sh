#!/usr/bin/env bash
set -euo pipefail

# Build client-app-web for wasm32-unknown-unknown (release), bundle web-shell/ and .wasm
# into the output directory (default: client-ui-rs/dist/rust-web), and report raw/gzip sizes + SHA-256.

SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_ROOT="$(cd -- "${SCRIPT_DIR}/.." && pwd)"
MANIFEST_PATH="${WORKSPACE_ROOT}/Cargo.toml"

TARGET="wasm32-unknown-unknown"
PACKAGE="client-app-web"
TARGET_DIR="${CARGO_TARGET_DIR:-${WORKSPACE_ROOT}/target}"
OUT_DIR="${AIAGENT_RUST_WEB_OUT_DIR:-${WORKSPACE_ROOT}/dist/rust-web}"
WEB_SHELL_DIR="${AIAGENT_RUST_WEB_SHELL_DIR:-}"
SKIP_BUILD=0

usage() {
  cat <<EOF
Usage: $(basename "$0") [OPTIONS] [OUT_DIR]

Options:
  --out-dir DIR       Output bundle directory (default: ${WORKSPACE_ROOT}/dist/rust-web)
  --web-shell DIR     Path to web-shell directory (default: auto-detect under client-ui-rs)
  --skip-build        Skip cargo build and package existing release .wasm artifact
  -h, --help          Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --out-dir)
      OUT_DIR="$2"
      shift 2
      ;;
    --web-shell)
      WEB_SHELL_DIR="$2"
      shift 2
      ;;
    --skip-build)
      SKIP_BUILD=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    -*)
      echo "[build-web-wasm] Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
    *)
      OUT_DIR="$1"
      shift
      ;;
  esac
done

if [[ -z "${WEB_SHELL_DIR}" ]]; then
  if [[ -d "${WORKSPACE_ROOT}/crates/${PACKAGE}/web-shell" ]]; then
    WEB_SHELL_DIR="${WORKSPACE_ROOT}/crates/${PACKAGE}/web-shell"
  elif [[ -d "${WORKSPACE_ROOT}/web-shell" ]]; then
    WEB_SHELL_DIR="${WORKSPACE_ROOT}/web-shell"
  else
    WEB_SHELL_DIR="${WORKSPACE_ROOT}/crates/${PACKAGE}/web-shell"
  fi
fi

if [[ "${SKIP_BUILD}" -eq 0 ]]; then
  echo "[build-web-wasm] Building ${PACKAGE} for ${TARGET} (release)..."
  cargo build \
    --manifest-path "${MANIFEST_PATH}" \
    --target "${TARGET}" \
    --release \
    -p "${PACKAGE}"
fi

WASM_RELEASE_DIR="${TARGET_DIR}/${TARGET}/release"
WASM_CRATE_NAME="${PACKAGE//-/_}"
WASM_FILE="${WASM_RELEASE_DIR}/${WASM_CRATE_NAME}.wasm"

if [[ ! -f "${WASM_FILE}" ]]; then
  WASM_FILE="$(find "${WASM_RELEASE_DIR}" -maxdepth 1 -type f -name "${WASM_CRATE_NAME}*.wasm" 2>/dev/null | head -n 1 || true)"
fi

if [[ -z "${WASM_FILE}" || ! -f "${WASM_FILE}" ]]; then
  echo "[build-web-wasm] ERROR: Built .wasm artifact not found in ${WASM_RELEASE_DIR}" >&2
  exit 1
fi

if [[ ! -d "${WEB_SHELL_DIR}" ]]; then
  echo "[build-web-wasm] ERROR: web-shell directory not found: ${WEB_SHELL_DIR}" >&2
  exit 1
fi

echo "[build-web-wasm] Staging bundle into ${OUT_DIR}..."
rm -rf "${OUT_DIR}"
mkdir -p "${OUT_DIR}"

cp -R "${WEB_SHELL_DIR}/." "${OUT_DIR}/"
cp -f "${WASM_FILE}" "${OUT_DIR}/$(basename "${WASM_FILE}")"

STAGED_WASM="${OUT_DIR}/$(basename "${WASM_FILE}")"

sha256_of() {
  local file="$1"
  if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "${file}" | awk '{print $1}'
  elif command -v shasum >/dev/null 2>&1; then
    shasum -a 256 "${file}" | awk '{print $1}'
  else
    echo "unavailable"
  fi
}

format_mib() {
  local bytes="$1"
  awk -v b="${bytes}" 'BEGIN { printf "%.3f MiB (%.1f KiB)", b / 1048576.0, b / 1024.0 }'
}

RAW_BYTES="$(wc -c < "${STAGED_WASM}" | tr -d '[:space:]')"
GZIP_BYTES="$(gzip -9 -c "${STAGED_WASM}" | wc -c | tr -d '[:space:]')"
WASM_SHA256="$(sha256_of "${STAGED_WASM}")"

echo "[build-web-wasm] Bundle ready: ${OUT_DIR}"
echo "[build-web-wasm] WASM artifact : $(basename "${STAGED_WASM}")"
echo "[build-web-wasm]   raw size    : ${RAW_BYTES} bytes ($(format_mib "${RAW_BYTES}"))"
echo "[build-web-wasm]   gzip size   : ${GZIP_BYTES} bytes ($(format_mib "${GZIP_BYTES}"))"
echo "[build-web-wasm]   sha256      : ${WASM_SHA256}"

echo "[build-web-wasm] Staged files (SHA-256):"
while IFS= read -r -d '' file; do
  rel="${file#"${OUT_DIR}/"}"
  f_sha="$(sha256_of "${file}")"
  f_bytes="$(wc -c < "${file}" | tr -d '[:space:]')"
  printf '  %s  %10s bytes  %s\n' "${f_sha}" "${f_bytes}" "${rel}"
done < <(find "${OUT_DIR}" -type f -print0 | sort -z)
