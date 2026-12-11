# R0 Dependency & License Audit — X Connector 2.0

- **Base `main` HEAD**: `9bf0036d8b773752c3c511004e8341acfdc53393`
- **Audit Date**: `2026-12-10`
- **Lockfile**: `backend/uv.lock` (verified `uv lock` + `uv sync --locked --python 3.13`)

## 1. Pinned Direct Additions (`backend/packages/connectors/pyproject.toml`)

| Package | Pinned Version | Source | License | Python 3.13 Wheel | Risk Notes |
|---|---|---|---|---|---|
| `twifork` | `==2.5.0` | PyPI (`twifork-2.5.0-py3-none-any.whl`) | MIT (`Copyright (c) 2024 d60`) | Pure Python | Imports as `twikit` (cannot coexist with upstream `twikit`). Extras `[impersonate]` and `[spaces]` excluded. |
| `twscrape` | `==0.21.1` | PyPI (`twscrape-0.21.1-py3-none-any.whl`, `sha256:96d21dd4...`) | MIT (`Copyright 2023 vladkens`) | Pure Python | Pulls `curl-cffi` + `aiosqlite` + `py-machineid`. Telemetry disabled (`TWS_TELEMETRY=0`), disk DB & `/tmp` dumps disabled. |
| `httpx` | `>=0.28,<1` (`0.28.1` locked) | PyPI | BSD-3-Clause | Pure Python | Already in workspace lockfile; now explicitly declared in `aiagent-connectors` for `AsyncBaseTransport`. |

## 2. Transitive Dependencies Added to `backend/uv.lock`

| Package | Locked Version | Brought By | License | Security / Audit Verdict |
|---|---|---|---|---|
| `aiosqlite` | `0.22.1` | `twscrape` | MIT | Permissive; bypassed in runtime by `InMemorySingleAccountPool` |
| `curl-cffi` | `0.17.1` | `twscrape` | MIT | Permissive; native libcurl/BoringSSL binary — in-process Sentinel transport bypasses it unless routed via Sentinel forward proxy |
| `fake-useragent` | `2.2.0` | `twscrape` | Apache-2.0 | Permissive; static UA data |
| `js2py-3-13` | `0.74.1` | `twifork` | MIT | Permissive; **HIGH RISK if invoked** (`EvalJs` on remote JS). Entry points (`Client.login`, `_ui_metrics`, `unlock`) strictly blocked in Adapter & verified by contract tests |
| `loguru` | `0.8.0` | `twscrape` | MIT | Permissive; sink configured to prevent secret leakage |
| `m3u8` | `6.0.0` | `twifork` | MIT | Permissive |
| `py-machineid` | `1.0.0` | `twscrape` | MIT | Permissive; used only by disabled telemetry (`TWS_TELEMETRY=0`) |
| `pyjsparser` | `2.7.1` | `js2py-3-13` | MIT | Permissive; sdist built cleanly on Python 3.13.18 |
| `pyotp` | `2.12.4` | `twifork`, `twscrape` | MIT | Permissive; TOTP login path not exposed |
| `six` | `1.17.0` | `js2py-3-13` | MIT | Permissive |
| `socksio` | `1.0.0` | `httpx[socks]` (`twifork`) | BSD-3-Clause | Permissive |
| `webvtt-py` | `0.9.0` | `twifork` | MIT | Permissive |
| `win32-setctime` | `1.2.1` | `loguru` (Windows marker) | MIT | Permissive (Windows only) |
| `winregistry` | `2.1.5` | `py-machineid` (Windows marker) | MIT | Permissive (Windows only) |

## 3. License Compliance Summary

- **Zero copyleft (GPL/AGPL/LGPL) dependencies introduced.** All new direct and transitive dependencies use permissive OSI licenses (MIT, Apache-2.0, BSD-3-Clause).
- **Legal Distinction Preserved**: MIT licensing of `twifork` and `twscrape` grants permission to redistribute/use the library code only; it does **not** grant permission to access X's service under X Terms of Service. External permission remains enforced via `ComplianceSpec.tos_approved` and fail-closed `BLOCKED_POLICY`.
