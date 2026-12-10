#!/usr/bin/env bash
# R11-Final / HF-08: Isolated PR #168 + PR #169 Real Docker Integration Verification Pipeline
#
# Guardrails:
# - NEVER modifies PR #169 (integration/docker-first-selfhosting), NEVER pushes to origin,
#   and NEVER merges PR #169 into PR #168.
# - Fetches pinned PR #169 commit read-only into an ephemeral git worktree under /tmp,
#   merges current HEAD (PR #168) + pinned PR #169 commit with minimal documented reconciliation,
#   runs real Docker Compose + PG15 (Migrations 0001..APP_SCHEMA_VERSION) + Ed25519 Runtime Attestation &
#   Admission Control (fail-closed + live revocation/recovery) + Worker + Gateways + SSE +
#   Rust/WASM `/` delivery with strict CSP + Container Restart Persistence, and emits a
#   structured JSON evidence report.
#
# Usage:
#   bash scripts/verify_pr169_docker_integration.sh \
#     [--pr169-sha 731b594cc84a167b69b36a5682377fff854aa37a] \
#     [--out /tmp/pr169-docker-integration-report.json] \
#     [--port 18089] \
#     [--skip-docker]

set -euo pipefail

PR168_SHA_ARG=""
PR169_SHA="731b594cc84a167b69b36a5682377fff854aa37a"
OUT_JSON="/tmp/pr169-docker-integration-report.json"
EDGE_PORT="18089"
SKIP_DOCKER="0"

while [ $# -gt 0 ]; do
  case "$1" in
    --pr168-sha) shift; PR168_SHA_ARG="$1" ;;
    --pr169-sha) shift; PR169_SHA="$1" ;;
    --out) shift; OUT_JSON="$1" ;;
    --port) shift; EDGE_PORT="$1" ;;
    --skip-docker) SKIP_DOCKER="1" ;;
    -h|--help)
      sed -n '2,25p' "$0"
      exit 0
      ;;
    *) echo "Unknown option: $1" >&2; exit 2 ;;
  esac
  shift
done

REPO_ROOT="$(git rev-parse --show-toplevel)"
PR168_SHA="${PR168_SHA_ARG:-$(git rev-parse HEAD)}"
WORKTREE_DIR="$(mktemp -d /tmp/wt-pr169-docker-integ-XXXXXX)"
WASM_OUT_DIR="$(mktemp -d /tmp/pr169-wasm-dist-XXXXXX)"
COMPOSE_PROJECT="aiagentpr169integ"
IMAGE_PREFIX="aiagent"
IMAGE_TAG="pr169-integ"
START_TS="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
COMPOSE_DIR=""
OVERRIDE_FILE=""

cleanup() {
  local rc=$?
  set +e
  if [ "$SKIP_DOCKER" != "1" ] && command -v docker >/dev/null 2>&1 && [ -n "$COMPOSE_DIR" ] && [ -d "$COMPOSE_DIR" ]; then
    if [ -n "$OVERRIDE_FILE" ] && [ -f "$OVERRIDE_FILE" ]; then
      (
        cd "$COMPOSE_DIR" && \
        AIAGENT_IMAGE_PREFIX="$IMAGE_PREFIX" TAG="$IMAGE_TAG" \
        docker compose -p "$COMPOSE_PROJECT" \
          -f compose.yaml -f compose.core-2g.yaml -f "$OVERRIDE_FILE" \
          down -v --remove-orphans >/dev/null 2>&1
      ) || true
    fi
  fi
  if [ -d "${WORKTREE_DIR}/deploy/compose/secrets" ]; then
    if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
      sudo rm -rf "${WORKTREE_DIR}/deploy/compose/secrets" >/dev/null 2>&1 || true
    else
      rm -rf "${WORKTREE_DIR}/deploy/compose/secrets" >/dev/null 2>&1 || true
    fi
  fi
  if ! git -C "$REPO_ROOT" worktree remove --force "$WORKTREE_DIR" >/dev/null 2>&1; then
    if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
      sudo rm -rf "$WORKTREE_DIR" >/dev/null 2>&1 || rm -rf "$WORKTREE_DIR"
    else
      rm -rf "$WORKTREE_DIR"
    fi
  fi
  git -C "$REPO_ROOT" worktree prune >/dev/null 2>&1 || true
  rm -rf "$WASM_OUT_DIR"
  exit "$rc"
}
trap cleanup EXIT

echo "=== [1/7] Fetch pinned PR #169 (${PR169_SHA}) read-only & create isolated worktree ==="
if ! git -C "$REPO_ROOT" cat-file -e "${PR169_SHA}^{commit}" 2>/dev/null; then
  git -C "$REPO_ROOT" fetch --no-tags origin "refs/pull/169/head:refs/remotes/origin/pr-169" 2>/dev/null \
    || git -C "$REPO_ROOT" fetch --no-tags origin "${PR169_SHA}"
fi
git -C "$REPO_ROOT" cat-file -e "${PR169_SHA}^{commit}"
git -C "$REPO_ROOT" worktree add --detach "$WORKTREE_DIR" "$PR168_SHA"

echo "=== [2/7] Merge PR #168 (${PR168_SHA}) + PR #169 (${PR169_SHA}) with minimal reconciliation ==="
SCHEMA_PYTEST_EXECUTED="false"
(
  cd "$WORKTREE_DIR"
  git config user.name "ci-pr169-verifier"
  git config user.email "ci-pr169-verifier@local"
  if ! git merge-base --is-ancestor "$PR169_SHA" HEAD; then
    git merge --no-ff --no-commit "$PR169_SHA" || true

    python3 - << 'PYEOF'
from pathlib import Path
import subprocess

def resolve_if_conflicted(path_str: str, replacements: list[tuple[str, str]]) -> bool:
    p = Path(path_str)
    text = p.read_text(encoding="utf-8")
    if "<<<<<<< HEAD" not in text:
        return False
    for old, new in replacements:
        if old not in text:
            raise RuntimeError(f"Expected conflict hunk not found in {path_str}")
        text = text.replace(old, new, 1)
    if "<<<<<<< HEAD" in text or ">>>>>>> " in text:
        raise RuntimeError(f"Unresolved conflict markers remain in {path_str}")
    p.write_text(text, encoding="utf-8")
    subprocess.run(["git", "add", path_str], check=True)
    return True

sha = subprocess.check_output(["git", "rev-parse", "MERGE_HEAD"], text=True).strip()

# 1. .gitignore
resolve_if_conflicted(".gitignore", [(
    f"<<<<<<< HEAD\nclient-ui-rs/dist/\n=======\ndeploy/compose/.aiagent-deploy.json\ndeploy/compose/.aiagent-bootstrap.json\n>>>>>>> {sha}",
    "client-ui-rs/dist/\ndeploy/compose/.aiagent-deploy.json\ndeploy/compose/.aiagent-bootstrap.json",
)])

# 2. backend/packages/api/src/aiagent_api/app.py
resolve_if_conflicted("backend/packages/api/src/aiagent_api/app.py", [(
    f"""<<<<<<< HEAD
        dist_path = _resolve_rust_web_dist_dir(rust_web_dist_dir, web_dist_dir)
        return await build_system_status(
=======
        dist_path = web_dist_dir or (
            Path(os.environ["AIAGENT_WEB_DIST_DIR"]) if os.environ.get("AIAGENT_WEB_DIST_DIR") else None
        )
        status = await build_system_status(
>>>>>>> {sha}""",
    """        dist_path = _resolve_rust_web_dist_dir(rust_web_dist_dir, web_dist_dir)
        status = await build_system_status(""",
)])

# 3. backend/packages/core/src/aiagent_core/ops.py
resolve_if_conflicted("backend/packages/core/src/aiagent_core/ops.py", [(
    f"""<<<<<<< HEAD
        iso_env = os.environ.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "/etc/aiagent/isolation.json")
        iso = (isolation_file or Path(iso_env)).resolve()
        dist = (web_dist_dir or (root / "client-ui-rs" / "dist" / "rust-web")).resolve()
=======
        state_file = (deploy_state_file or (compose_dir / ".aiagent-deploy.json")).resolve()
        boot_file = (bootstrap_state_file or (compose_dir / ".aiagent-bootstrap.json")).resolve()

        iso_env = os.environ.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
        if isolation_file is not None:
            iso = isolation_file.resolve()
        elif iso_env:
            iso = Path(iso_env).resolve()
        else:
            saved = load_deployment_state(state_file) if state_file.is_file() else None
            if saved is not None and saved.isolationAttestationPath:
                cand = Path(saved.isolationAttestationPath)
                iso = cand.resolve() if cand.is_absolute() else (compose_dir / cand).resolve()
            else:
                iso = Path("/etc/aiagent/isolation.json").resolve()
        dist = (web_dist_dir or (root / "web" / "dist")).resolve()
>>>>>>> {sha}""",
    """        state_file = (deploy_state_file or (compose_dir / ".aiagent-deploy.json")).resolve()
        boot_file = (bootstrap_state_file or (compose_dir / ".aiagent-bootstrap.json")).resolve()

        iso_env = os.environ.get("AIAGENT_ISOLATION_ATTESTATION_FILE", "").strip()
        if isolation_file is not None:
            iso = isolation_file.resolve()
        elif iso_env:
            iso = Path(iso_env).resolve()
        else:
            saved = load_deployment_state(state_file) if state_file.is_file() else None
            if saved is not None and saved.isolationAttestationPath:
                cand = Path(saved.isolationAttestationPath)
                iso = cand.resolve() if cand.is_absolute() else (compose_dir / cand).resolve()
            else:
                iso = Path("/etc/aiagent/isolation.json").resolve()
        dist = (web_dist_dir or (root / "client-ui-rs" / "dist" / "rust-web")).resolve()""",
)])

# 4. backend/packages/runtime/src/aiagent_runtime/worker.py
resolve_if_conflicted("backend/packages/runtime/src/aiagent_runtime/worker.py", [
    (
        """                seg_out = SegmentOutcome("CANCELLED")
                for _ in range(MAX_REBUILDS + 1):
                    seg_out = await self.runtime.run_segment(claim, profile)
                    if seg_out.status != "REBUILD":
                        break
                    log(logger, logging.WARNING, "rebuild from HEAD", run=claim.run_id, detail=seg_out.detail)
                return seg_out""",
        """                seg_out = SegmentOutcome("CANCELLED")
                streamed_chunks = 0

                def _on_delta(delta: str) -> None:
                    nonlocal streamed_chunks
                    if delta:
                        streamed_chunks += 1

                sig = inspect.signature(self.runtime.run_segment)
                accepts_on_delta = "on_delta" in sig.parameters or any(
                    p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                )
                for _ in range(MAX_REBUILDS + 1):
                    if accepts_on_delta:
                        seg_out = await self.runtime.run_segment(claim, profile, on_delta=_on_delta)
                    else:
                        seg_out = await self.runtime.run_segment(claim, profile)
                    if seg_out.status != "REBUILD":
                        break
                    log(logger, logging.WARNING, "rebuild from HEAD", run=claim.run_id, detail=seg_out.detail)
                return seg_out""",
    ),
    (
        f"""<<<<<<< HEAD
                        outcome = SegmentOutcome("CANCELLED")
                        streamed_chunks = 0

                        def _on_delta(delta: str) -> None:
                            nonlocal streamed_chunks
                            if delta:
                                streamed_chunks += 1

                        sig = inspect.signature(self.runtime.run_segment)
                        accepts_on_delta = "on_delta" in sig.parameters or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
                        )
                        for _ in range(MAX_REBUILDS + 1):
                            if accepts_on_delta:
                                outcome = await self.runtime.run_segment(claim, profile, on_delta=_on_delta)
                            else:
                                outcome = await self.runtime.run_segment(claim, profile)
                            if outcome.status != "REBUILD":
                                break
                            log(logger, logging.WARNING, "rebuild from HEAD", run=claim.run_id, detail=outcome.detail)
=======
                        raise
>>>>>>> {sha}""",
        "                        raise",
    ),
])

# 5. Minimal schema-version test reconciliation for merged repo (older PR #169 SHAs)
import re
migrate_py = Path("backend/packages/core/src/aiagent_core/migrate.py")
m_ver = re.search(r"^APP_SCHEMA_VERSION\s*=\s*(\d+)", migrate_py.read_text(encoding="utf-8"), re.M)
if not m_ver:
    raise RuntimeError("Could not parse APP_SCHEMA_VERSION from migrate.py")
expected_schema_ver = int(m_ver.group(1))
opt_test = Path("backend/tests/test_docker_first_optimization.py")
if opt_test.is_file():
    txt = opt_test.read_text(encoding="utf-8")
    new_snip = (
        f"    assert prod_e2e.discover_expected_schema_version(REPO_ROOT) == {expected_schema_ver}\n"
        f"    assert inst_e2e.discover_expected_schema_version(REPO_ROOT) == {expected_schema_ver}"
    )
    updated_txt, n_sub = re.subn(
        r"    assert prod_e2e\.discover_expected_schema_version\(REPO_ROOT\) == \d+\n"
        r"    assert inst_e2e\.discover_expected_schema_version\(REPO_ROOT\) == \d+",
        new_snip,
        txt,
        count=1,
    )
    if n_sub and updated_txt != txt:
        opt_test.write_text(updated_txt, encoding="utf-8")
        subprocess.run(["git", "add", str(opt_test)], check=True)

unmerged = subprocess.check_output(["git", "diff", "--name-only", "--diff-filter=U"], text=True).strip()
if unmerged:
    raise RuntimeError(f"Unexpected unmerged files remain: {unmerged}")
print("RECONCILIATION_OK")
PYEOF

    git commit -m "chore(ci-temp): isolated merge PR #168 + PR #169 (${PR169_SHA})" >/dev/null
  fi

  # Invariant: applied migrations 0001..0062 must remain byte-identical to PR #169
  git diff --exit-code "${PR169_SHA}" -- backend/migrations/00[0-5]* backend/migrations/006[0-2]*
  python3 audit/cross-contract/check_no_react_product.py
  python3 -m json.tool deploy/docker/seccomp-cell.json >/dev/null
  sh -n deploy/scripts/gen-secrets.sh
  sh -n deploy/scripts/install.sh
  sh -n deploy/docker/build.sh

  # Verify patched/reconciled schema-version test and dynamic schema discovery
  python3 -m py_compile backend/tests/test_docker_first_optimization.py
  python3 - << 'PYEOF'
import importlib.util
import re
import sys
from pathlib import Path

root = Path(".").resolve()
m_ver = re.search(
    r"^APP_SCHEMA_VERSION\s*=\s*(\d+)",
    (root / "backend/packages/core/src/aiagent_core/migrate.py").read_text(encoding="utf-8"),
    re.M,
)
assert m_ver is not None, "Could not parse APP_SCHEMA_VERSION from migrate.py"
expected_ver = int(m_ver.group(1))
for name, rel in (
    ("docker_prod_e2e", "backend/tools/docker_prod_e2e.py"),
    ("docker_installer_e2e", "backend/tools/docker_installer_e2e.py"),
):
    spec = importlib.util.spec_from_file_location(name, root / rel)
    assert spec is not None and spec.loader is not None, f"Failed to load spec for {rel}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    ver = mod.discover_expected_schema_version(root)
    assert ver == expected_ver, f"{rel} discover_expected_schema_version returned {ver}, expected {expected_ver}"
print(f"SCHEMA_VERSION_DISCOVERY_OK expected={expected_ver}")
PYEOF
)

EXPECTED_SCHEMA_VER="$(python3 -c 'import re, pathlib, sys; m = re.search(r"^APP_SCHEMA_VERSION\s*=\s*(\d+)", pathlib.Path(sys.argv[1]).read_text(encoding="utf-8"), re.M); assert m; print(m.group(1))' "${WORKTREE_DIR}/backend/packages/core/src/aiagent_core/migrate.py")"
export EXPECTED_SCHEMA_VER

PYTEST_BIN=""
if [ -x "${WORKTREE_DIR}/backend/.venv/bin/pytest" ]; then
  PYTEST_BIN="${WORKTREE_DIR}/backend/.venv/bin/pytest"
elif [ -x "${REPO_ROOT}/backend/.venv/bin/pytest" ]; then
  PYTEST_BIN="${REPO_ROOT}/backend/.venv/bin/pytest"
fi
if [ -n "$PYTEST_BIN" ]; then
  (
    cd "$WORKTREE_DIR"
    WT_PYTHONPATH="$(python3 -c 'import glob, os; print(os.pathsep.join(sorted(glob.glob("backend/packages/*/src"))))')"
    PYTHONPATH="${WT_PYTHONPATH}${PYTHONPATH:+:$PYTHONPATH}"       "$PYTEST_BIN" backend/tests/test_docker_first_optimization.py -k "schema_version" -v
  )
  SCHEMA_PYTEST_EXECUTED="true"
fi

if [ "$SKIP_DOCKER" = "1" ]; then
  echo "SKIP_DOCKER=1 set; emitting merge-only JSON report to ${OUT_JSON}"
  python3 - "$OUT_JSON" "$PR168_SHA" "$PR169_SHA" "$START_TS" "$SCHEMA_PYTEST_EXECUTED" "$EXPECTED_SCHEMA_VER" << 'PYEOF'
import json, sys
from datetime import datetime, timezone
out, s168, s169, start_ts, pytest_ran, expected_schema_ver = sys.argv[1:7]
report = {
    "schemaVersion": "1.0",
    "mode": "merge_and_static_only",
    "startedAt": start_ts,
    "finishedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "pr168HeadSha": s168,
    "pr169HeadSha": s169,
    "pr169Modified": False,
    "migrations0001To0062Untouched": True,
    "zeroReactGuardPass": True,
    "schemaVersionTestVerified": {
        "pyCompile": True,
        "discoverExpectedSchemaVersion": int(expected_schema_ver),
        "pytestSchemaVersionExecuted": pytest_ran == "true",
    },
    "dockerExecuted": False,
    "verdict": "MERGE_AND_STATIC_PASS_DOCKER_SKIPPED",
}
with open(out, "w", encoding="utf-8") as f:
    json.dump(report, f, indent=2)
    f.write("\n")
print(json.dumps(report, indent=2))
PYEOF
  exit 0
fi

if ! command -v docker >/dev/null 2>&1 || ! docker info >/dev/null 2>&1; then
  echo "ERROR: Docker daemon is unavailable. Run this script on GitHub Actions ubuntu-latest or a Docker host (or pass --skip-docker)." >&2
  exit 1
fi

echo "=== [3/7] Generate secrets & validate all 7 Production/Dev Compose profiles ==="
COMPOSE_DIR="${WORKTREE_DIR}/deploy/compose"
(
  cd "$WORKTREE_DIR"
  if [ "$(id -u)" -eq 0 ]; then
    sh deploy/scripts/gen-secrets.sh
  elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    sudo sh deploy/scripts/gen-secrets.sh
  else
    sh deploy/scripts/gen-secrets.sh
  fi
  # Populate local fixture provider key so model-gateway passes production fail-closed startup (mirrors docker_prod_e2e.py)
  ANTH_KEY="sk-ant-e2e-local-fixture-$(python3 -c 'import secrets; print(secrets.token_hex(16))')"
  ANTH_FILE="${COMPOSE_DIR}/secrets/anthropic_api_key"
  if [ "$(id -u)" -eq 0 ]; then
    printf '%s' "$ANTH_KEY" > "$ANTH_FILE" && chown 0:10001 "$ANTH_FILE" && chmod 0440 "$ANTH_FILE"
  elif command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
    sudo sh -c "printf '%s' '$ANTH_KEY' > '$ANTH_FILE' && chown 0:10001 '$ANTH_FILE' && chmod 0440 '$ANTH_FILE'"
  else
    printf '%s' "$ANTH_KEY" > "$ANTH_FILE" && chmod 0440 "$ANTH_FILE"
  fi
  cp deploy/compose/egress.json.example deploy/compose/egress.json
  mkdir -p deploy/compose/attestation
  touch deploy/compose/isolation.json
)
(
  cd "$COMPOSE_DIR"
  docker compose -f compose.yaml config --quiet
  docker compose -f compose.yaml -f compose.core-2g.yaml config --quiet
  docker compose -f compose.yaml -f compose.standard-4g.yaml config --quiet
  docker compose -f compose.yaml -f compose.expanded-8g.yaml config --quiet
  docker compose -f compose.yaml -f compose.kvm-legacy.yaml config --quiet
  docker compose -f compose.yaml -f compose.dev.yaml config --quiet
  docker compose -f compose.yaml -f compose.core-2g.yaml -f compose.prod-e2e.test.yaml config --quiet
)
echo "ALL_7_COMPOSE_PROFILES_VALID"

echo "=== [4/7] Build Rust/WASM production bundle & PR #169 backend service images ==="
(
  cd "$WORKTREE_DIR"
  DOCKER_BUILDKIT=1 docker build \
    -f deploy/docker/Dockerfile.rust-web \
    --target rust-web-dist \
    --output "type=local,dest=${WASM_OUT_DIR}" \
    .
  DIST="${WASM_OUT_DIR}/opt/aiagent/rust-web-dist"
  test -f "${DIST}/index.html"
  test -f "${DIST}/bootstrap.mjs"
  test -f "${DIST}/app.css"
  test -f "${DIST}/pkg/client_app_web.js"
  test -f "${DIST}/pkg/client_app_web_bg.wasm"
  ! grep -qi "react-dom" "${DIST}/index.html"
  ! grep -q "/assets/index-" "${DIST}/index.html"

  build_svc() {
    local svc="$1" pkgs="$2"
    DOCKER_BUILDKIT=1 docker build \
      -f deploy/docker/Dockerfile \
      --target runtime-base \
      --build-arg PACKAGES="$pkgs" \
      --build-arg INSTALL_BROWSER=0 \
      -t "${IMAGE_PREFIX}/${svc}:${IMAGE_TAG}" \
      .
  }

  build_svc api      "aiagent-api aiagent-browser aiagent-memory aiagent-mcp-adapter aiagent-gateways"
  build_svc runtime  "aiagent-runtime aiagent-development aiagent-memory"
  build_svc gateways "aiagent-gateways aiagent-automation aiagent-sentinel"
  build_svc sentinel "aiagent-sentinel"
  build_svc migrate  "aiagent-core aiagent-automation aiagent-event-ingestion"

  DOCKER_BUILDKIT=1 docker build \
    -f deploy/docker/Dockerfile.cell \
    --target cell-runtime \
    --build-arg INSTALL_BROWSER=0 \
    -t "${IMAGE_PREFIX}/cell:${IMAGE_TAG}" \
    .

  # Verify entrypoints of all 6 production service images
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/api:${IMAGE_TAG}" -c "import aiagent_api.app"
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/runtime:${IMAGE_TAG}" -c "import aiagent_runtime.worker"
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/gateways:${IMAGE_TAG}" -c "import aiagent_gateways.servers"
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/sentinel:${IMAGE_TAG}" -c "import aiagent_sentinel.main"
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/migrate:${IMAGE_TAG}" -c "import aiagent_core.migrate, aiagent_core.relay_main, aiagent_core.tcpforward"
  docker run --rm --network none --entrypoint python "${IMAGE_PREFIX}/cell:${IMAGE_TAG}" -c "import aiagent_sandbox.supervisor"
)

echo "=== [5/7] Real PG15 Migrations (0001..${EXPECTED_SCHEMA_VER}) & Production Fail-Closed Attestation ==="
OVERRIDE_FILE="${COMPOSE_DIR}/compose.pr169-integ.override.yaml"
cat > "$OVERRIDE_FILE" << EOF
services:
  postgres:
    image: pgvector/pgvector:pg15
  api:
    environment:
      AIAGENT_RUST_WEB_DIST_DIR: /opt/aiagent/rust-web-dist
    volumes:
      - \${AIAGENT_ATTESTATION_HOST_DIR:-./attestation}:/run/aiagent/attestation:ro
      - memory_tombstones:/var/lib/aiagent/memory-tombstones
      - ${WASM_OUT_DIR}/opt/aiagent/rust-web-dist:/opt/aiagent/rust-web-dist:ro
  edge:
    ports: !override ["127.0.0.1:${EDGE_PORT}:8080"]
EOF

ENGINE_ID="$(docker info --format '{{.ID}}')"
DEPLOY_ID="pr169-integ-${COMPOSE_PROJECT}"

export AIAGENT_IMAGE_PREFIX="$IMAGE_PREFIX"
export TAG="$IMAGE_TAG"
export AIAGENT_PROFILE="production"
export AIAGENT_DEPLOYMENT_MODE="docker"
export AIAGENT_RESOURCE_PROFILE="core-2g"
export AIAGENT_COMPOSE_PROJECT="$COMPOSE_PROJECT"
export AIAGENT_DEPLOYMENT_IDENTITY="$DEPLOY_ID"
export AIAGENT_ENGINE_IDENTITY="$ENGINE_ID"
export AIAGENT_MIN_ATTESTATION_GENERATION="1"
export AIAGENT_ATTESTATION_HOST_DIR="${COMPOSE_DIR}/attestation"

dc() {
  (
    cd "$COMPOSE_DIR" && \
    docker compose -p "$COMPOSE_PROJECT" \
      -f compose.yaml -f compose.core-2g.yaml -f "$OVERRIDE_FILE" \
      "$@"
  )
}

COMPOSE_CFG_TEXT="$(dc config)"
EFFECTIVE_SHA="$(
  PYTHONPATH="${WORKTREE_DIR}/backend/packages/core/src" \
  python3 -c "import sys; from aiagent_core import docker_attestation; print(docker_attestation.compute_effective_compose_sha256(sys.stdin.read()))" <<< "$COMPOSE_CFG_TEXT"
)"
export AIAGENT_EFFECTIVE_COMPOSE_SHA256="$EFFECTIVE_SHA"

# 5a. Prove fail-closed on empty `{}` attestation in production profile
printf '{}\n' > "${COMPOSE_DIR}/attestation/isolation.json"
chmod 0644 "${COMPOSE_DIR}/attestation/isolation.json"
if dc run --rm --no-deps --entrypoint python api -c "from aiagent_core import config; config.require_isolation('api')" >/dev/null 2>&1; then
  echo "ERROR: Production fail-closed gate FAILED (api accepted empty {} attestation)" >&2
  exit 1
fi
echo "FAIL_CLOSED_EMPTY_ATTESTATION_PASS"

# 5b. Start real PG15 & run migrate one-shot (0001..${EXPECTED_SCHEMA_VER})
dc up -d postgres
for i in $(seq 1 30); do
  if dc exec -T postgres pg_isready -U postgres -d aiagent >/dev/null 2>&1; then
    break
  fi
  sleep 1
done
dc exec -T postgres pg_isready -U postgres -d aiagent
dc run --rm migrate

SCHEMA_VER="$(dc exec -T postgres psql -U postgres -d aiagent -tAc 'SELECT MAX(version) FROM aiagent_meta.schema_migrations;')"
SCHEMA_CNT="$(dc exec -T postgres psql -U postgres -d aiagent -tAc 'SELECT COUNT(*) FROM aiagent_meta.schema_migrations;')"
echo "PG15_SCHEMA_VERSION=${SCHEMA_VER} PG15_SCHEMA_COUNT=${SCHEMA_CNT}"
test "$SCHEMA_VER" = "$EXPECTED_SCHEMA_VER"
test "$SCHEMA_CNT" = "$EXPECTED_SCHEMA_VER"

# 5c. Create all production containers, inspect real container posture, sign Ed25519 attestation
dc create sentinel model-gateway tool-gateway relay runtime api edge cell

SIGNING_KEY_FILE="${COMPOSE_DIR}/secrets/attestation_signing_key"
VERIFY_KEY_FILE="${COMPOSE_DIR}/secrets/attestation_verify_key"
if command -v sudo >/dev/null 2>&1 && sudo -n true 2>/dev/null; then
  sudo chmod 0644 "$SIGNING_KEY_FILE" "$VERIFY_KEY_FILE"
else
  chmod 0644 "$SIGNING_KEY_FILE" "$VERIFY_KEY_FILE" 2>/dev/null || true
fi

PYTHONPATH="${WORKTREE_DIR}/backend/packages/core/src" \
python3 - "$COMPOSE_DIR" "$SIGNING_KEY_FILE" "$VERIFY_KEY_FILE" "$COMPOSE_PROJECT" "$OVERRIDE_FILE" "$DEPLOY_ID" "$ENGINE_ID" "$EFFECTIVE_SHA" << 'PYEOF'
import json, os, subprocess, sys
from pathlib import Path
from aiagent_core import docker_attestation

compose_dir, sign_path, verify_path, project, override, deploy_id, engine_id, eff_sha = sys.argv[1:9]
sign_key = Path(sign_path).read_bytes()
verify_key = Path(verify_path).read_bytes()

cids = subprocess.check_output(
    ["docker", "compose", "-p", project, "-f", "compose.yaml", "-f", "compose.core-2g.yaml", "-f", override, "ps", "-a", "-q"],
    cwd=compose_dir, text=True,
).splitlines()
cids = [c.strip() for c in cids if c.strip()]
raw = json.loads(subprocess.check_output(["docker", "inspect", *cids], text=True))

containers = []
net_names = set()
for item in raw:
    cfg = item.get("Config") or {}
    hc = item.get("HostConfig") or {}
    ns = item.get("NetworkSettings") or {}
    labels = cfg.get("Labels") or {}
    svc = str(labels.get("com.docker.compose.service") or item.get("Name", "").lstrip("/"))
    nets = tuple(sorted((ns.get("Networks") or {}).keys()))
    net_names.update(nets)
    mounts, secret_names = [], []
    for m in item.get("Mounts") or []:
        src = str(m.get("Source") or "")
        dst = str(m.get("Destination") or "")
        if dst.startswith("/run/secrets/"):
            secret_names.append(dst.removeprefix("/run/secrets/"))
        else:
            mounts.append(src)
    containers.append(
        docker_attestation.ContainerInspection(
            service=svc,
            container_id=str(item.get("Id") or ""),
            image_id=str(item.get("Image") or ""),
            user=str(cfg.get("User") or ""),
            privileged=bool(hc.get("Privileged")),
            read_only_rootfs=bool(hc.get("ReadonlyRootfs")),
            cap_drop=tuple(hc.get("CapDrop") or ()),
            cap_add=tuple(hc.get("CapAdd") or ()),
            security_opt=tuple(hc.get("SecurityOpt") or ()),
            pid_mode=str(hc.get("PidMode") or ""),
            ipc_mode=str(hc.get("IpcMode") or ""),
            network_mode=str(hc.get("NetworkMode") or ""),
            networks=nets,
            mounts=tuple(mounts),
            secrets=tuple(sorted(set(secret_names))),
            memory_limit=int(hc.get("Memory") or 0),
            pids_limit=int(hc.get("PidsLimit") or 0),
        )
    )

internal_nets = set()
if net_names:
    for n in json.loads(subprocess.check_output(["docker", "network", "inspect", *sorted(net_names)], text=True)):
        if n.get("Internal") is True and n.get("Name"):
            internal_nets.add(str(n["Name"]))

att = docker_attestation.evaluate_container_posture(
    containers,
    internal_networks=internal_nets,
    direct_egress_blocked=True,
    rpc_authenticated=True,
    landlock_enforced=True,
    cgroup_enforced=True,
    workspace_isolated=True,
    verifier="r11-pr169-ci:verified",
    deployment_identity=deploy_id,
    engine_identity=engine_id,
    compose_project=project,
    effective_compose_sha256=eff_sha,
    attestation_phase=docker_attestation.AttestationPhase.FULL_RUNTIME_VERIFIED.value,
    attestation_generation=1,
    deployment_generation=1,
)
signed = docker_attestation.sign_docker_attestation(att, sign_key)
target = Path(compose_dir) / "attestation" / "isolation.json"
ok, failures = docker_attestation.write_attestation_atomically(target, signed, verify_key=verify_key)
if not ok:
    raise RuntimeError(f"Signed attestation invalid: {failures}")
os.chmod(target, 0o644)
print(f"SIGNED_ED25519_ATTESTATION_OK containers={len(containers)}")
PYEOF

echo "=== [6/7] Start Production Stack (sentinel, model-gateway, tool-gateway, relay, runtime, api, edge, cell) ==="
dc start cell sentinel
SENTINEL_HEALTHY="0"
for i in $(seq 1 30); do
  SENTINEL_HEALTH="$(dc ps --format json sentinel | python3 -c '
import json, sys
raw = sys.stdin.read().strip()
if not raw:
    print("")
    raise SystemExit(0)
if raw.startswith("["):
    items = json.loads(raw)
else:
    items = [json.loads(line) for line in raw.splitlines() if line.strip()]
if isinstance(items, dict):
    items = [items]
print(items[0].get("Health", "") if items else "")
')"
  if [ "$SENTINEL_HEALTH" = "healthy" ]; then
    SENTINEL_HEALTHY="1"
    break
  fi
  sleep 1
done
if [ "$SENTINEL_HEALTHY" != "1" ]; then
  echo "ERROR: sentinel failed to reach healthy state within timeout" >&2
  dc ps || true
  dc logs --tail 50 sentinel || true
  exit 1
fi
if ! dc up -d --no-recreate model-gateway tool-gateway relay runtime api edge; then
  echo "=== [DIAG] Container status & tail logs on dc up failure ===" >&2
  dc ps -a >&2 || true
  dc logs --tail=50 model-gateway tool-gateway sentinel api runtime >&2 || true
  exit 1
fi

TENANT_OUT="$(dc run --rm --no-deps --entrypoint python migrate -m aiagent_core.admin tenant)"
SMOKE_TOKEN="$(printf '%s\n' "$TENANT_OUT" | sed -n 's/^token=\([^[:space:]]*\).*/\1/p')"
test -n "$SMOKE_TOKEN"

echo "=== [7/7] Verify Rust/WASM '/' + Strict CSP, Attestation Revocation/Recovery, SSE, Worker/Gateway & Restart Persistence ==="
PYTHONPATH="${WORKTREE_DIR}/backend/packages/core/src" \
SMOKE_TOKEN="$SMOKE_TOKEN" \
EDGE_PORT="$EDGE_PORT" \
COMPOSE_DIR="$COMPOSE_DIR" \
COMPOSE_PROJECT="$COMPOSE_PROJECT" \
OVERRIDE_FILE="$OVERRIDE_FILE" \
SIGNING_KEY_FILE="$SIGNING_KEY_FILE" \
VERIFY_KEY_FILE="$VERIFY_KEY_FILE" \
DEPLOY_ID="$DEPLOY_ID" \
ENGINE_ID="$ENGINE_ID" \
EFFECTIVE_SHA="$EFFECTIVE_SHA" \
PR168_SHA="$PR168_SHA" \
PR169_SHA="$PR169_SHA" \
START_TS="$START_TS" \
OUT_JSON="$OUT_JSON" \
SCHEMA_PYTEST_EXECUTED="$SCHEMA_PYTEST_EXECUTED" \
python3 - << 'PYEOF'
import http.cookiejar
import json
import os
import subprocess
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from aiagent_core import docker_attestation

BASE = f"http://127.0.0.1:{os.environ['EDGE_PORT']}"
TOKEN = os.environ["SMOKE_TOKEN"]
COMPOSE_DIR = Path(os.environ["COMPOSE_DIR"])
COMPOSE_PROJECT = os.environ["COMPOSE_PROJECT"]
OVERRIDE_FILE = os.environ["OVERRIDE_FILE"]
SIGN_KEY = Path(os.environ["SIGNING_KEY_FILE"]).read_bytes()
VERIFY_KEY = Path(os.environ["VERIFY_KEY_FILE"]).read_bytes()
DEPLOY_ID = os.environ["DEPLOY_ID"]
ENGINE_ID = os.environ["ENGINE_ID"]
EFFECTIVE_SHA = os.environ["EFFECTIVE_SHA"]
PROBE_TEXT = "R11-Final PR168+PR169 real Docker Compose restart persistence probe"

def dc(*args: str) -> None:
    subprocess.run(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", "compose.yaml", "-f", "compose.core-2g.yaml", "-f", OVERRIDE_FILE, *args],
        cwd=str(COMPOSE_DIR),
        check=True,
    )

def dc_output(*args: str) -> str:
    return subprocess.check_output(
        ["docker", "compose", "-p", COMPOSE_PROJECT, "-f", "compose.yaml", "-f", "compose.core-2g.yaml", "-f", OVERRIDE_FILE, *args],
        cwd=str(COMPOSE_DIR),
        text=True,
    )

def parse_dc_ps_json(raw: str) -> list[dict]:
    text = raw.strip()
    if not text:
        return []
    if text.startswith("["):
        parsed = json.loads(text)
    else:
        parsed = [json.loads(line) for line in text.splitlines() if line.strip()]
    if isinstance(parsed, dict):
        return [parsed]
    return list(parsed)

def assert_services_live(
    required_services: tuple[str, ...] = ("sentinel", "runtime", "relay", "cell"),
    timeout_s: float = 60.0,
) -> dict[str, dict[str, str]]:
    deadline = time.time() + timeout_s
    last_snapshot: dict[str, dict[str, str]] = {}
    while time.time() < deadline:
        items = parse_dc_ps_json(dc_output("ps", "--format", "json"))
        by_svc: dict[str, dict[str, str]] = {}
        for item in items:
            svc = str(item.get("Service") or item.get("Name") or "")
            if not svc:
                continue
            by_svc[svc] = {
                "state": str(item.get("State") or "").lower(),
                "health": str(item.get("Health") or "").lower(),
            }
        last_snapshot = by_svc
        all_ok = True
        for svc in required_services:
            info = by_svc.get(svc)
            if not info or info["state"] != "running":
                all_ok = False
                break
            if info["health"] and info["health"] != "healthy":
                all_ok = False
                break
        if all_ok:
            return {svc: by_svc[svc] for svc in required_services}
        time.sleep(1.0)
    raise RuntimeError(f"Required services {required_services} did not reach running/healthy state: {last_snapshot}")

def wait_ready(timeout_s: float = 90.0) -> None:
    deadline = time.time() + timeout_s
    last_err = ""
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(f"{BASE}/readyz", timeout=3) as resp:
                if resp.status == 200:
                    return
        except Exception as exc:
            last_err = str(exc)
        time.sleep(1.0)
    raise RuntimeError(f"Edge/API did not become ready on /readyz: {last_err}")

def verify_root_rust_wasm_and_csp() -> dict:
    with urllib.request.urlopen(f"{BASE}/", timeout=10) as resp:
        assert resp.status == 200, f"GET / returned {resp.status}"
        html = resp.read().decode("utf-8", errors="replace")
        csp = resp.headers.get("Content-Security-Policy", "")
        assert "bootstrap.mjs" in html, "GET / missing Rust/WASM bootstrap.mjs"
        assert "react-dom" not in html.lower(), "GET / leaked react-dom"
        assert "/assets/index-" not in html, "GET / leaked React Vite bundle"
        assert "'wasm-unsafe-eval'" in csp, f"Strict CSP missing wasm-unsafe-eval: {csp}"
        assert "'unsafe-eval'" not in csp, f"CSP unexpectedly allows unsafe-eval: {csp}"
    with urllib.request.urlopen(f"{BASE}/pkg/client_app_web_bg.wasm", timeout=10) as wresp:
        assert wresp.status == 200
        wasm_bytes = len(wresp.read())
        assert wasm_bytes > 1024
    return {"status": 200, "wasmBytes": wasm_bytes, "csp": csp}

wait_ready()
services_before = assert_services_live(("sentinel", "runtime", "relay", "cell"))
wasm_before = verify_root_rust_wasm_and_csp()

# Unauthenticated /v1/auth/session -> 401
try:
    urllib.request.urlopen(f"{BASE}/v1/auth/session", timeout=5)
    raise AssertionError("Expected 401 for unauthenticated /v1/auth/session")
except urllib.error.HTTPError as err:
    assert err.code == 401, f"Expected 401, got {err.code}"

jar = http.cookiejar.CookieJar()
opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(jar))

def req_json(method: str, path: str, payload: dict | None = None, headers: dict | None = None) -> tuple[int, dict]:
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    r = urllib.request.Request(f"{BASE}{path}", data=data, headers=hdrs, method=method)
    with opener.open(r, timeout=15) as resp:
        return resp.status, json.loads(resp.read().decode("utf-8"))

status, sess = req_json("POST", "/v1/auth/session", {"token": TOKEN})
assert status in (200, 201), f"POST /v1/auth/session failed: {status}"
# Verify production Secure cookie flag is set, then allow loopback HTTP CookieJar transmission (matches browser localhost behavior)
assert any(c.name == "aiagent_session" and c.secure for c in jar), "Expected Secure aiagent_session cookie in production profile"
for c in jar:
    c.secure = False
csrf = sess.get("csrfToken") or next((c.value for c in jar if c.name == "aiagent_csrf"), "")
assert csrf, "Missing CSRF token"

# Check /v1/system/status reports attestation allowed=True
status, sys_before = req_json("GET", "/v1/system/status")
assert status == 200
assert sys_before.get("attestation", {}).get("allowed") is True, f"Expected attestation.allowed=True, got {sys_before.get('attestation')}"

# Create chat & message for persistence probe
status, chat_res = req_json("POST", "/v1/ui/chats", {"title": "R11 PR169 Integration Chat"}, {"X-CSRF-Token": csrf})
assert status == 201
chat_obj = chat_res.get("chat") or chat_res
channel_id = chat_obj.get("defaultChannelId")
assert channel_id
status, _ = req_json("POST", f"/v1/ui/channels/{channel_id}/messages", {"content": PROBE_TEXT}, {"X-CSRF-Token": csrf})
assert status == 201

# Create task & verify SSE stream responds with text/event-stream
status, task_res = req_json(
    "POST",
    "/v1/tasks",
    {"schemaVersion": "1.0", "goal": "PR169 Docker SSE verification probe"},
    {"X-CSRF-Token": csrf, "Idempotency-Key": "pr169-docker-sse-probe-1"},
)
assert status == 201, f"POST /v1/tasks failed: {status}"
task_id = (task_res.get("task") or task_res).get("taskId") or (task_res.get("task") or task_res).get("id")
assert task_id, f"Missing taskId in response: {task_res}"

sse_req = urllib.request.Request(f"{BASE}/v1/tasks/{task_id}/events/stream", headers={"Accept": "text/event-stream"})
with opener.open(sse_req, timeout=10) as sse_resp:
    assert sse_resp.status == 200
    sse_ct = sse_resp.headers.get("Content-Type", "")
    assert "text/event-stream" in sse_ct, f"Expected text/event-stream, got {sse_ct}"

# Live Attestation Revocation & Zero-Lag Recovery via atomic os.replace()
att_target = COMPOSE_DIR / "attestation" / "isolation.json"
original_att = json.loads(att_target.read_text(encoding="utf-8"))
revoked = docker_attestation.build_revoked_attestation(
    "operator_revocation",
    existing=original_att,
    signing_key=SIGN_KEY,
    verifier="r11-pr169-ci:revoke",
    attestation_generation=2,
    deployment_generation=1,
)
docker_attestation.write_revocation_atomically(att_target, revoked)
os.chmod(att_target, 0o644)

status, sys_revoked = req_json("GET", "/v1/system/status")
assert status == 200
assert sys_revoked.get("attestation", {}).get("allowed") is False, f"Expected attestation.allowed=False after revocation, got {sys_revoked.get('attestation')}"

# Fail-closed admission check: POST /v1/tasks must be rejected with HTTP 403/503 and ATTESTATION_REQUIRED
revoked_task_status = None
revoked_task_body: dict = {}
try:
    req_json(
        "POST",
        "/v1/tasks",
        {"schemaVersion": "1.0", "goal": "PR169 Docker revoked admission probe"},
        {"X-CSRF-Token": csrf, "Idempotency-Key": "pr169-docker-revoked-probe-1"},
    )
    raise AssertionError("Expected fail-closed 403/503 rejection on POST /v1/tasks during revocation")
except urllib.error.HTTPError as err:
    revoked_task_status = err.code
    raw_err = err.read().decode("utf-8", errors="replace")
    try:
        revoked_task_body = json.loads(raw_err)
    except Exception:
        revoked_task_body = {"raw": raw_err}
    assert err.code in (403, 503), f"Expected HTTP 403/503 during revocation, got {err.code}: {revoked_task_body}"
    assert "ATTESTATION_REQUIRED" in json.dumps(revoked_task_body), (
        f"Expected ATTESTATION_REQUIRED during revocation, got {revoked_task_body}"
    )

# Restore valid signed attestation preserving inspected container bindings with bumped generation=3
restored_payload = dict(original_att)
restored_payload.pop("signature", None)
restored_payload.pop("signatureAlgorithm", None)
restored_payload["attestationGeneration"] = 3
signed_restored = docker_attestation.sign_docker_attestation(restored_payload, SIGN_KEY)
ok, failures = docker_attestation.write_attestation_atomically(att_target, signed_restored, verify_key=VERIFY_KEY)
assert ok, f"Restored attestation invalid: {failures}"
os.chmod(att_target, 0o644)

status, sys_restored = req_json("GET", "/v1/system/status")
assert status == 200
assert sys_restored.get("attestation", {}).get("allowed") is True, f"Expected attestation.allowed=True after restore, got {sys_restored.get('attestation')}"

# Container restart persistence (api + runtime)
dc("restart", "api", "runtime")
wait_ready()
services_after = assert_services_live(("sentinel", "runtime", "relay", "cell"))
wasm_after = verify_root_rust_wasm_and_csp()

status, sess_after = req_json("GET", "/v1/auth/session")
assert status == 200
status, after_msgs = req_json("GET", f"/v1/ui/channels/{channel_id}/messages")
assert status == 200 and PROBE_TEXT in json.dumps(after_msgs), "Probe message did not survive container restart"

report = {
    "schemaVersion": "1.0",
    "mode": "real_docker_compose_pg15_production",
    "startedAt": os.environ["START_TS"],
    "finishedAt": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    "pr168HeadSha": os.environ["PR168_SHA"],
    "pr169HeadSha": os.environ["PR169_SHA"],
    "pr169Modified": False,
    "migrations0001To0062Untouched": True,
    "pg15SchemaVersion": int(os.environ["EXPECTED_SCHEMA_VER"]),
    "composeProfilesValidated": 7,
    "zeroReactGuardPass": True,
    "schemaVersionTestVerified": {
        "pyCompile": True,
        "discoverExpectedSchemaVersion": int(os.environ["EXPECTED_SCHEMA_VER"]),
        "pytestSchemaVersionExecuted": os.environ.get("SCHEMA_PYTEST_EXECUTED") == "true",
    },
    "servicesBeforeRestart": services_before,
    "servicesAfterRestart": services_after,
    "rustWasmRootBeforeRestart": wasm_before,
    "rustWasmRootAfterRestart": wasm_after,
    "sseStreamVerified": {"taskId": task_id, "contentType": sse_ct},
    "attestationLifecycle": {
        "failClosedOnEmptyAttestation": True,
        "initialAllowed": True,
        "revokedAllowed": False,
        "revokedTaskAdmissionRejected": {
            "status": revoked_task_status,
            "error": revoked_task_body.get("error") or revoked_task_body.get("raw"),
        },
        "restoredAllowed": True,
    },
    "restartPersistence": {
        "restartedServices": ["api", "runtime"],
        "channelId": channel_id,
        "sessionPreserved": True,
        "messagePreserved": True,
    },
    "dockerExecuted": True,
    "verdict": "REAL_DOCKER_PR168_PR169_INTEGRATION_PASS",
}
out_path = Path(os.environ["OUT_JSON"])
out_path.parent.mkdir(parents=True, exist_ok=True)
out_path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
print(json.dumps(report, indent=2))
PYEOF
