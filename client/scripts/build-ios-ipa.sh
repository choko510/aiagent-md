#!/usr/bin/env bash
set -euo pipefail

# Build unsigned arm64 device IPA for sideloading / self-signing (e.g. LiveContainer, AltStore).
SCRIPT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CRATE_DIR="${WORKSPACE_DIR}/crates/client-app-ios"
HEADERS_DIR="${CRATE_DIR}/include"
IOS_DIR="${WORKSPACE_DIR}/ios"
OUT_DIR="${IOS_DIR}/Frameworks"
XCFRAMEWORK_PATH="${OUT_DIR}/ClientAppIosFFI.xcframework"
TARGET_DIR="${CARGO_TARGET_DIR:-${WORKSPACE_DIR}/target}"
IPA_OUT="${1:-${WORKSPACE_DIR}/dist/aiagent-ios-unsigned.ipa}"

if [[ "$(uname -s)" != "Darwin" ]] || ! command -v xcodebuild >/dev/null 2>&1; then
  echo "[PARKED_EXTERNAL] macOS + Xcode (xcodebuild) is required to build unsigned iOS IPA." >&2
  exit 2
fi

echo "==> Ensuring Rust iOS device target is installed..."
rustup target add aarch64-apple-ios

echo "==> Building libclient_app_ios.a for aarch64-apple-ios..."
cargo build --manifest-path "${WORKSPACE_DIR}/Cargo.toml" \
  --release \
  --locked \
  --target aarch64-apple-ios \
  -p client-app-ios

DEVICE_LIB="${TARGET_DIR}/aarch64-apple-ios/release/libclient_app_ios.a"
if [[ ! -f "${DEVICE_LIB}" ]]; then
  echo "ERROR: Missing device staticlib at ${DEVICE_LIB}" >&2
  exit 1
fi

rm -rf "${XCFRAMEWORK_PATH}"
mkdir -p "${OUT_DIR}"
xcodebuild -create-xcframework \
  -library "${DEVICE_LIB}" -headers "${HEADERS_DIR}" \
  -output "${XCFRAMEWORK_PATH}"

BUILD_DIR="${WORKSPACE_DIR}/build/ios-device"
rm -rf "${BUILD_DIR}"
echo "==> Building unsigned Release AiAgentSpaces.app for iphoneos (arm64)..."
xcodebuild \
  -project "${IOS_DIR}/AiAgentSpaces.xcodeproj" \
  -target AiAgentSpaces \
  -configuration Release \
  -sdk iphoneos \
  -destination 'generic/platform=iOS' \
  ARCHS=arm64 \
  ONLY_ACTIVE_ARCH=NO \
  CODE_SIGNING_ALLOWED=NO \
  CODE_SIGNING_REQUIRED=NO \
  CODE_SIGN_IDENTITY="" \
  CONFIGURATION_BUILD_DIR="${BUILD_DIR}" \
  build

APP_PATH="${BUILD_DIR}/AiAgentSpaces.app"
if [[ ! -d "${APP_PATH}" ]]; then
  echo "ERROR: Expected app bundle missing at ${APP_PATH}" >&2
  exit 1
fi

STAGE_DIR="${WORKSPACE_DIR}/build/ipa-stage"
rm -rf "${STAGE_DIR}"
mkdir -p "${STAGE_DIR}/Payload" "$(dirname "${IPA_OUT}")"
cp -R "${APP_PATH}" "${STAGE_DIR}/Payload/"
rm -f "${IPA_OUT}"
(
  cd "${STAGE_DIR}"
  zip -r -y -9 "${IPA_OUT}" Payload
)
echo "==> Unsigned IPA ready: ${IPA_OUT}"
