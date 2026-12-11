#!/usr/bin/env bash
set -euo pipefail

# Build ClientAppIosFFI.xcframework (aarch64-apple-ios + aarch64-apple-ios-sim)
# and run an unsigned iOS Simulator build of AiAgentSpaces.xcodeproj on macOS runners.

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
WORKSPACE_DIR="$(cd "${SCRIPT_DIR}/.." && pwd)"
CRATE_DIR="${WORKSPACE_DIR}/crates/client-app-ios"
HEADERS_DIR="${CRATE_DIR}/include"
IOS_DIR="${WORKSPACE_DIR}/ios"
OUT_DIR="${IOS_DIR}/Frameworks"
XCFRAMEWORK_PATH="${OUT_DIR}/ClientAppIosFFI.xcframework"
TARGET_DIR="${CARGO_TARGET_DIR:-${WORKSPACE_DIR}/target}"

if [[ "$(uname -s)" != "Darwin" ]] || ! command -v xcodebuild >/dev/null 2>&1; then
  echo "[PARKED_EXTERNAL] macOS + Xcode (xcodebuild) is required to package ClientAppIosFFI.xcframework and run unsigned iOS Simulator builds." >&2
  echo "Hint: On Linux hosts, verify the Rust staticlib cross-compile with:" >&2
  echo "  cargo check --target aarch64-apple-ios -p client-app-ios" >&2
  exit 2
fi

echo "==> Ensuring Rust iOS targets are installed..."
rustup target add aarch64-apple-ios aarch64-apple-ios-sim

echo "==> Building libclient_app_ios.a for aarch64-apple-ios (device)..."
cargo build --manifest-path "${WORKSPACE_DIR}/Cargo.toml" \
  --release \
  --target aarch64-apple-ios \
  -p client-app-ios

echo "==> Building libclient_app_ios.a for aarch64-apple-ios-sim (simulator)..."
cargo build --manifest-path "${WORKSPACE_DIR}/Cargo.toml" \
  --release \
  --target aarch64-apple-ios-sim \
  -p client-app-ios

DEVICE_LIB="${TARGET_DIR}/aarch64-apple-ios/release/libclient_app_ios.a"
SIM_LIB="${TARGET_DIR}/aarch64-apple-ios-sim/release/libclient_app_ios.a"

if [[ ! -f "${DEVICE_LIB}" ]]; then
  echo "ERROR: Missing device staticlib at ${DEVICE_LIB}" >&2
  exit 1
fi
if [[ ! -f "${SIM_LIB}" ]]; then
  echo "ERROR: Missing simulator staticlib at ${SIM_LIB}" >&2
  exit 1
fi

echo "==> Creating ${XCFRAMEWORK_PATH}..."
rm -rf "${XCFRAMEWORK_PATH}"
mkdir -p "${OUT_DIR}"

xcodebuild -create-xcframework \
  -library "${DEVICE_LIB}" -headers "${HEADERS_DIR}" \
  -library "${SIM_LIB}" -headers "${HEADERS_DIR}" \
  -output "${XCFRAMEWORK_PATH}"

echo "==> Running unsigned iOS Simulator build for AiAgentSpaces.xcodeproj..."
xcodebuild \
  -project "${IOS_DIR}/AiAgentSpaces.xcodeproj" \
  -target AiAgentSpaces \
  -configuration Debug \
  -sdk iphonesimulator \
  -destination 'generic/platform=iOS Simulator' \
  ARCHS=arm64 \
  ONLY_ACTIVE_ARCH=NO \
  CODE_SIGNING_ALLOWED=NO \
  CODE_SIGNING_REQUIRED=NO \
  build

echo "==> iOS XCFramework and unsigned Simulator build succeeded."
