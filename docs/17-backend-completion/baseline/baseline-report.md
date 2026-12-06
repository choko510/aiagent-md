# Wave 0 Baseline Report

- **Captured At:** `2026-12-06T15:08:17Z`
- **Baseline SHA:** `9665cdcc4337afbf6ab425970a7fbdc2769b0282`
- **Environment:** Python `.venv` `3.13.18`, `uv 0.13.13`, 2 vCPU, 7.8 GiB RAM, Chromium `/usr/bin/chromium`, local PostgreSQL: `False`, `/dev/kvm`: `False`.
- **Main CI Status:** All 4 workflows (`backend`, `agent-runtime-conformance`, `package-isolation`, `spec-audit`) = `success`.

## Static Checks
- `gen_contracts.py --check`: **PASS**
- `ruff check . ../deploy/kvm`: **PASS**
- `ruff format --check . ../deploy/kvm`: **PASS** (582 files)
- `mypy` (all 20 packages + `deploy/kvm`): **PASS** (330 source files, 0 issues)

## Test Execution Baseline
- **Total Collected (`backend/`):** `1,140` tests
- **Isolated Package Suites:** `648 passed, 1 failed, 3 skipped` in `58.53s`
  - Failure: `packages/development/tests/test_code_intelligence_integration.py::test_unavailable_and_process_timeout` (sandbox `/tmp` is `noexec`, preventing execution of disposable `slow-git` fixture).
- **Wave 4 Local & Marketplace Suites:** `50 passed, 0 failed, 4 skipped` in `18.06s`
- **PostgreSQL Integration (Local):** `NOT_RUN` (no local PostgreSQL server binary in sandbox; verified via GitHub Actions `postgres:16` service).
- **KVM Two-VM Topology:** `NOT_RUN` (no `/dev/kvm` in sandbox).
- **Live Paid/External Providers:** `NOT_RUN` (offline deterministic baseline).
