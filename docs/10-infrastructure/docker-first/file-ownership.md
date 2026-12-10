# File Ownership & Parallel Execution Boundaries

- **Campaign**: `docker-first-selfhosting-20261209`
- **Orchestrator**: Coordinates waves D0–D8, owns shared configuration, integration, commits, and cumulative Draft PR updates.

## Primary Owned Directories

| Area | Primary Owner | Waves |
| --- | --- | --- |
| `backend/packages/core/src/aiagent_core/{config.py,docker_attestation.py,rpc.py,recovery_observability.py}` | Agent A (Security & Execution Infra) | D1, D2 |
| `backend/packages/sandbox/src/aiagent_sandbox/{supervisor.py,landlock.py}` | Agent A (Security & Execution Infra) | D2 |
| `deploy/docker/seccomp-cell.json`, `deploy/nftables/docker-egress-host.nft` | Agent A (Security & Execution Infra) | D2 |
| `backend/packages/core/src/aiagent_core/resources.py` | Agent B (Performance & Resource Optimization) | D3, D6 |
| `backend/packages/browser/src/aiagent_browser/worker.py` | Agent B (Performance & Resource Optimization) | D3 |
| `backend/packages/memory/src/aiagent_memory/mem0_adapter.py` | Agent B (Performance & Resource Optimization) | D3 |
| `backend/tools/measure_resources.py`, `backend/tools/docker_soak_bench.py` | Agent B (Performance & Resource Optimization) | D3, D6 |
| `deploy/docker/{Dockerfile,Dockerfile.cell,build.sh}`, `.dockerignore` | Agent B + Agent C | D3, D4, D5 |
| `deploy/compose/{compose.yaml,compose.dev.yaml,compose.core-2g.yaml,compose.standard-4g.yaml,compose.expanded-8g.yaml,compose.kvm-legacy.yaml,postgres.conf}` | Agent C (Deployment & Productization) | D1, D3, D4, D6 |
| `backend/packages/core/src/aiagent_core/{ops.py,platform_doctor.py}` | Agent C (Deployment & Productization) | D4, D5 |
| `deploy/scripts/{aiagent-ops,aiagent-ops.py,gen-secrets.sh,install.sh,install.ps1,wsl2-helper.ps1}` | Agent C (Deployment & Productization) | D4, D5 |
| `.github/workflows/docker-first-ci.yml` | Orchestrator | D7 |
| `docs/00-foundation/architecture-decisions.md`, `docs/10-infrastructure/docker-first/*`, `README.md` | Orchestrator | D0–D8 |
| `backend/tests/test_docker_first_*.py` | Agents A/B/C + Orchestrator | D1–D7 |

## Strictly Protected (Do Not Edit)

- `web/`, `client-ui-rs/`, `ui-shared/`, `ui-experiments/`, `contracts/ui/`
- `backend/migrations/`
- `backend/packages/api/`
- `backend/packages/core/src/aiagent_core/{commands.py,control.py,migrate.py,ui_customization.py}`
- `backend/packages/gateways/src/aiagent_gateways/{model_gateway.py,multimodal_executor.py,providers.py,servers.py}`
- `backend/packages/runtime/src/aiagent_runtime/worker.py`
- `.github/workflows/{backend.yml,ui-spaces-v8.yml,rust-mobile-client-ci.yml}`
