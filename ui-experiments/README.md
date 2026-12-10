# `ui-experiments/` (Development & Benchmark Tooling Only)

This directory contains **development-only** reference probes and benchmark harnesses.
Nothing in this directory is linked into, imported by, or shipped with any production build (`backend/`, `web/`, or `client-ui-rs/`).

## Active Dev / Benchmark Harnesses
- `v8-reference-probe/` — Reference probe for UI layout/token verification (dev-only archive).
- `wave4-web-bench/` — Standalone Chromium benchmark harness for Wave 4/R8/R9 Web WASM acceptance.
- `wave4-windows-bench/` — Standalone Windows benchmark harness for Desktop egui acceptance.

## Removed Superseded PoCs (R9-H)
The following superseded Wave 0 / R0 PoC directories were removed during the R9 Product Simplification Campaign (full history preserved in git):
- `react-baseline/` (superseded by `client-ui-rs/crates/client-app-web`)
- `rust-mobile-r0-poc/` (superseded by `client-ui-rs/crates/client-app-{android,ios}`)
- `spaces-v8-egui/` (superseded by `client-ui-rs/crates/client-app-desktop`)
