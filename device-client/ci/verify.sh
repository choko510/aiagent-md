#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
command -v cargo >/dev/null || { echo 'cargo missing: NOT_RUN' >&2; exit 2; }
cargo fmt --all -- --check
# Linux/WSL validates the portable core, exec engine, drivers, and transport.
# Tauri's Linux build requires separate GTK/WebKit dependencies and is not a native GUI test.
cargo clippy -p aiagent-device-core -p aiagent-device-exec -p aiagent-device-drivers -p aiagent-device-transport --all-targets --locked -- -D warnings
cargo test -p aiagent-device-core -p aiagent-device-exec -p aiagent-device-drivers -p aiagent-device-transport --locked
# Clippy checks all targets and cargo test builds the same package set;
# a separate cargo check with identical features and lockfile adds no target coverage.
# Build the integration-fixture WSS client example so Python <-> Rust cross-process E2E runs in CI.
cargo build -p aiagent-device-drivers --example device_wss_client --features integration-fixture --locked
