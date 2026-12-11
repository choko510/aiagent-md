# Open PR Conflict Ledger

Checked at campaign start (`2026-12-11`) against `main` (`74e1dcbf4cfc0a965572292237e0d9e6c8cbe190`).

| Open PR | Branch | Scope | Shared Files with Universal Connectivity | Conflict Mitigation Strategy |
|---|---|---|---|---|
| **PR #174** | `audit/spec-to-product-exhaustive` | `docs/18-specification-product-audit/**` | None | Zero code overlap; do not touch `docs/18-specification-product-audit/`. |
| **PR #175** | `integration/kanaria-native-asr` | Kanaria Japanese ASR integration (`backend/packages/multimodal/**`, `asr_routes.py`, `compose.asr.yaml`) | `backend/packages/api/src/aiagent_api/app.py`, `backend/packages/core/src/aiagent_core/migrate.py`, `backend/packages/gateways/src/aiagent_gateways/{executors,model_gateway,tool_gateway}.py`, `deploy/docker/build.sh` | Keep our changes in `app.py` isolated to middleware registration & `connectivity` router mounting; place new connectivity/device logic in dedicated modules (`connectivity.py`, `device_executor.py`); do not modify `multimodal/`, `asr_routes.py`, or `compose.asr.yaml`. |
