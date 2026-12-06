# Disposable ntlint dry-run fixture

This fixture pins `noul-testlint` 0.1.1 and its transitive npm archives in
`package-lock.json` (integrity hashes). It is a local smoke test, not an
execution adapter, authenticated source projection, production Cell image, or
network isolation proof. Do not use it with private source.

With Node.js >=24 and npm available, from this directory:

```sh
npm ci --ignore-scripts --no-audit --no-fund
node node_modules/noul-testlint/dist/main.mjs check sample/test_sample.py --dry-run --arm bare --cache none
```

The bundled sample is synthetic. `--dry-run` makes no provider request, outputs
human-readable estimates rather than JSONL, and does not establish a hard cost
or token ceiling. The scan command is deliberately absent: the upstream client
uses Typesafe's `/v1/systemone`, and the existing isolated execution path has no
authorized provider transport for this command. Both `bare` and `file` disclose
test bodies on a real scan; `file` also discloses implementation text. Do not
provide credentials to this fixture. The lockfile is not an image digest or
runtime attestation; production needs an independently verified, immutable Cell
image and a fixed approved recipe. No `npx` is needed at execution time.

## Linux Supervisor fixture

The following opt-in integration test uses synthetic source, the existing Source
Broker, Supervisor and signed command receipt. The opt-in dry-run transport
returns only a strictly parsed estimate and the original receipt. It checks the
receipt signature, recipe and stdout digest, including negative tamper tests.
The opt-in Gateway lifecycle can persist and re-fetch the envelope using the
existing scoped command receipt transaction. The normal receipt reader rejects
the envelope and no product endpoint has been added.
The fixture uses a `static-check` command descriptor solely to exercise the
existing test/development command path; it is not a required-gate result.

Build the SCIP fixture first as described in `../scip_cell_fixture/README.md`,
then, from the repository root on Linux/WSL with Docker:

```sh
fixture=backend/packages/development/scripts/ntlint_cell_fixture
docker build -t codex-ntlint-offline-fixture "$fixture"
docker build -f "$fixture/Dockerfile.supervisor" -t codex-ntlint-supervisor-fixture "$fixture"
docker run --rm --read-only --network none --cap-add SYS_ADMIN \
  --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --memory 2g --pids-limit 256 --tmpfs /tmp:exec,mode=1777,size=256m \
  -e AIAGENT_SCIP_FIXTURE=1 -e AIAGENT_NTLINT_FIXTURE=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e PYTHONPATH=/w/packages/domain/src:/w/packages/core/src:/w/packages/gateways/src:/w/packages/sandbox/src:/w/packages/development/src \
  --mount "type=bind,src=$PWD/backend,dst=/w,readonly" --workdir /w \
  codex-ntlint-supervisor-fixture python -m pytest -q --noconftest -p no:cacheprovider -c /dev/null tests/test_command_supervisor_fixture.py
```

The offline image has a digest-pinned Node base and npm integrity lock. The
Supervisor image also inherits a locally built SCIP fixture and is not a
reproducible production image. Docker shares the host kernel; privileged test
settings, synthetic grants and the locally measured Node and package files do not establish canonical
production DB admission, full toolchain/image attestation, a separate VM, or
production provider egress. Keep this fixture offline and do not mount private source.

`backend/tests/test_ntlint_dry_run_e2e.py` additionally exercises canonical DB
admission, the opt-in `AuthorizedCommandExecutor`, transfer, receipt persistence,
reconciliation and re-fetch with disposable PostgreSQL and synthetic grants.
Set `AIAGENT_NTLINT_PG_E2E=1` and `AIAGENT_TEST_PG_URL` to a disposable
PostgreSQL superuser URL, then run that test inside the privileged fixture with
the backend test dependencies available. It checks both `NO_TESTS` and an
estimate for a synthetic test. `NtlintDryRunReceiptReader.read` returns the
advisory estimate; the ordinary command receipt reader rejects that receipt.
This is not a test or review gate. The Development API requires an explicitly
configured trusted runner; the default installation does not supply one.

For a separately provisioned Supervisor, setting
`AIAGENT_SANDBOX_NTLINT_DRY_RUN=enabled` alongside the existing source-broker
configuration enables the fixed offline recipe in the `test` or `development`
profile. The Broker reconstructs each recipe from its verified selected
manifest, so file selection need not be fixed at startup. Production remains
unavailable pending execution/image attestation. This setting alone does not
configure the project source provider, Gateway dispatch or UI.
When the current canonical snapshot uses the existing `python-scip-v1` full
projection, the Broker may stage that authenticated full projection and the
fixed dry-run command examines only the selected files. The dry-run sends no
source to an external Provider, and the full-projection completeness check
remains required.

## Configured development path

The Development API/UI can use the actual dry-run in an explicitly provisioned
`development` profile. The current implementation supports one operator-bound
Python repository/branch per source worker and paths/arm from one exact,
operator-approved fixed dry-run recipe for the active Run. It does not create
approvals or a Run on the user's behalf. A missing, expired, revoked or
mismatched binding, recipe, Run lease or worker is reported as unavailable.

### Preparing one development dry-run approval

`sandbox_exec` dispatches immediately after its Run proposal is recorded. An
operator therefore approves the fixed command before the agent proposes it.
Run the helper from `backend` with the dedicated `aiagent_ops` DSN (file-backed
in a deployed environment). It validates the active Cycle, plan, current
snapshot and Run lease, then displays the exact paths, arm, commit, image,
toolchain digest and offline argv. Type `APPROVE` at the prompt to record one
immutable recipe approval. It only accepts the fixed `noul-testlint 0.1.1`
`--dry-run` command; this approval does not authorize a Provider scan.

```sh
AIAGENT_PROFILE=development \
AIAGENT_OPS_DSN_FILE=/run/secrets/ops_dsn \
AIAGENT_OPERATOR=alice \
uv run --locked python -m aiagent_gateways.ntlint_operator_approval \
  --tenant-id "$TENANT_ID" \
  --cycle-id "$CYCLE_ID" \
  --path tests/test_api.py \
  --arm bare \
  --toolchain-sha256 "$AIAGENT_NTLINT_TOOLCHAIN_SHA256" \
  --image-digest "$AIAGENT_NTLINT_IMAGE_DIGEST" \
  --approval-ref DEV-1234
```

The `AIAGENT_OPERATOR` label and `--approval-ref` must identify the human
approval record used by the operator. Use one `--path` per selected test and
approve the complete intended list in order. Migration `0051` stores this
ordered path list and arm as metadata on the immutable operator approval so the
Development UI can show the exact approved selection before execution. Older
approvals without this metadata do not appear in the user-request candidate
list.

The Development UI's explicit request endpoint is
`POST /v1/development/projects/{project}/cycles/{cycle}/ntlint/dry-run/user-request`.
It accepts the exact approved paths/arm and a CSPRNG UUID `requestId` generated
for that click. A repeated HTTP request must reuse the same request ID; the
Gateway binds it to a sanitized user entry on the isolated `subagent:ntlint`
Run stream and the ordinary Tool Intent/Attempt/effect ledger. A changed owner,
scope, arguments, approval or request ID conflicts or is denied. If the browser
loses the response while an attempt is `SENDING` or `UNKNOWN`, the Gateway does
not retry the command automatically. The Gateway rechecks the active owner,
workspace, plan, snapshot, recipe, toolchain and image before dispatch. This
user-originated path needs an active canonical Run/lease and the isolated source
worker/runtime, but no assistant tool proposal.

The existing `POST .../ntlint/dry-run` endpoint retains its earlier proposal
contract: it dispatches only an exact committed `sandbox_exec` proposal and can
be replayed by the Agent through standard `ToolGateway.submit`. These routes
share the fixed CLI executor and receipt history while keeping the origin of a
request explicit. The Product API fixture covers both the legacy proposal
replay and the user-request path; the user-request case creates no assistant
`sandbox_exec` proposal.

Run `python -m aiagent_sandbox.ntlint_source_worker` **inside an isolated
execution Cell**, never in the trusted control process. Set
`AIAGENT_NTLINT_ISOLATED_WORKER=1`, `AIAGENT_NTLINT_GIT_REPOSITORY`,
`AIAGENT_NTLINT_GIT_EXECUTABLE`, `AIAGENT_NTLINT_GIT_JOURNAL`,
`AIAGENT_NTLINT_GIT_BRANCH`, `AIAGENT_NTLINT_GIT_TENANT`,
`AIAGENT_NTLINT_GIT_BINDING`, `AIAGENT_NTLINT_GIT_WORKER_ID`,
`AIAGENT_NTLINT_GATEWAY_UID`, and `AIAGENT_NTLINT_GIT_WORKER_ENDPOINT`.
The journal is a private, pre-created directory; the endpoint is a private Unix
socket accessible to the configured Gateway UID. Supply distinct hex keys via
`AIAGENT_NTLINT_GIT_RPC_KEY_FILE`, `AIAGENT_NTLINT_GIT_GRANT_KEY_FILE`,
`AIAGENT_NTLINT_GIT_TRANSFER_KEY_FILE`, `AIAGENT_NTLINT_GIT_RESULT_KEY_FILE`,
and `AIAGENT_NTLINT_GIT_JOURNAL_KEY_FILE`.

For the Tool Gateway, set `AIAGENT_NTLINT_DRY_RUN_ENABLED=1`, the same worker
endpoint and matching RPC/grant/transfer key files, the existing
`AIAGENT_SANDBOX_ENDPOINT`, `AIAGENT_SANDBOX_RPC_KEY_FILE`,
`AIAGENT_SANDBOX_SOURCE_TICKET_KEY_FILE`, `AIAGENT_SANDBOX_GRANT_KEY_FILE`,
`AIAGENT_SANDBOX_CAPTURE_KEY_FILE`, `AIAGENT_NTLINT_CAPTURE_ROOT`,
`AIAGENT_NTLINT_TOOLCHAIN_SHA256`, and `AIAGENT_NTLINT_IMAGE_DIGEST`. Keys
must be distinct; the capture root must be a pre-created private directory.
Enable `AIAGENT_SANDBOX_NTLINT_DRY_RUN=enabled` on the existing Supervisor.
Then select the project and committed cycle with its active Run in Development,
review the approved test files and arm, and run dry-run. The UI sends the
request ID with the click and reuses it for retries of that same request. A
successful run writes only a sanitized estimate,
selected paths, commit/snapshot identity and receipt references to the dedicated
`agent.ntlint_dry_run_history` index. The UI can list this summary after the Run
lease expires. Source and receipt bodies stay in their existing stores behind
their lease checks. History is returned only while the owner/workspace/project/
cycle and current snapshot binding still match; revoked executions or recipes
are hidden. Migrations `0050` and `0051` add the scoped history index and the
approved path metadata used by the UI.

These Unix-socket development components require external isolation; a shared
kernel setup is **development only**, not production VM attestation. Live
Provider scanning remains unavailable. The API fixture uses a synthetic Git
repository, test keys and a test-only peer-UID override; it is not a production
isolation or real Provider test.

To run the Product API → fixed CLI → signed receipt → history path, use a
disposable PostgreSQL cluster reachable from Docker. From the repository root
on Linux/WSL, first build the offline and Supervisor fixture images as shown
above, then run:

```sh
docker run --rm -i --read-only --network bridge --cap-add SYS_ADMIN \
  --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --memory 4g --pids-limit 256 --tmpfs /tmp:exec,mode=1777,size=3g \
  -e UV_PROJECT_ENVIRONMENT=/tmp/ntlint-api-venv \
  -e UV_CACHE_DIR=/tmp/ntlint-uv-cache \
  -e MPLCONFIGDIR=/tmp/matplotlib \
  -e AIAGENT_NTLINT_PRODUCT_API_E2E=1 \
  -e AIAGENT_NTLINT_ARTIFACT_E2E=1 \
  -e AIAGENT_TEST_PG_URL='postgresql://postgres:REPLACE@host.docker.internal:55432/postgres' \
  -e PYTHONDONTWRITEBYTECODE=1 \
  --mount "type=bind,source=$PWD/backend,target=/w,readonly" \
  --workdir /tmp codex-ntlint-supervisor-fixture python - <<'PY'
import shutil
import subprocess

ignore = shutil.ignore_patterns(
    ".venv", ".venv-windows", ".mypy_cache", ".pytest_cache", ".ruff_cache",
    "__pycache__", "*.egg-info", "node_modules",
)
shutil.copytree("/w", "/tmp/backend", ignore=ignore)
command = [
    "uv", "run", "--locked", "pytest", "-q", "-p", "no:cacheprovider",
    "-c", "/dev/null", "tests/test_ntlint_dry_run_product_api_e2e.py",
]
raise SystemExit(subprocess.run(command, cwd="/tmp/backend").returncode)
PY
```

The outer fixture container needs network access to PostgreSQL. The dry-run runs
inside the Supervisor's restricted Cell and uses no Provider endpoint. This
test verifies that the sanitized history remains available after the Run lease
expires and disappears if the execution is revoked. Git, operator approval and
keys are synthetic; the test is not production VM or Provider evidence.

## Offline CLI/JSONL compatibility

After building `codex-ntlint-offline-fixture`, run from `backend` on Linux/WSL:

```sh
AIAGENT_NTLINT_MOCK_E2E=1 uv run --locked pytest -q tests/test_ntlint_cli_fixture.py
```

This runs the real pinned CLI against an in-container loopback mock using only
the committed synthetic sample, with Docker `--network none`. It checks real
JSONL against the existing parser and verifies an artificial 401 is incomplete.
It does not exercise the real Typesafe API, authorized egress, production Cell,
or an authenticated execution Artifact. The canned responses are not quality
measurements or verified findings.

`tests/test_ntlint_provider.py` exercises the single-send forward-proxy adapter
with synthetic authority, Credential Broker and local proxy. It verifies denial,
unknown-result handling and no automatic retry. `tests/test_ntlint_disclosure_pg.py`
also checks that the real Sentinel currently refuses this Tool's egress. There
is no wired durable send authority, Cell bridge or production credential broker.

With a separately created disposable PostgreSQL cluster, this opt-in test also
passes the real CLI's synthetic output through a **synthetic signed receipt**,
the encrypted Execution Artifact Store, parser and mock reviewers:

```sh
AIAGENT_NTLINT_ARTIFACT_E2E=1 AIAGENT_TEST_PG_URL="$DISPOSABLE_PG_URL" \
  uv run --locked pytest -q tests/test_ntlint_artifacts_pg.py
```

It verifies scoping, restart rehydration, expiry, revocation, separate Artifact
encryption domains and that missing mandatory tests keep the gate closed. It
does not prove the signed receipt came from a real Cell: the test signs a
synthetic execution record, and the Provider is the local mock.

To exercise the same Artifact, Adaptive Testing and reviewer path with the
actual CLI process under the test Supervisor, run `tests/test_ntlint_artifacts_pg.py`
inside the privileged Supervisor fixture with disposable PostgreSQL and backend
test dependencies, setting `AIAGENT_NTLINT_CELL_ARTIFACT_E2E=1`,
`AIAGENT_NTLINT_ARTIFACT_E2E=1`, and `AIAGENT_NTLINT_BRIDGE_FIXTURE=1`.
The test uses canonical DB execution/session fencing and authenticated Source
Broker transfer of a synthetic Git projection, then signs the actual Supervisor
result with a test key. The pinned CLI request passes through the existing
`NtlintTypesafeSender` adapter to a loopback-only forward-proxy mock; its
credential, authority reservation, Sentinel permit and reviewer decisions are
synthetic. Scan registration is enabled only by an explicit test-profile
fixture setting; the default Broker rejects it. No real Provider request or
external egress is involved, and this is not a production VM.

## Test-only Cell bridge

After the images above are built, the following runs the pinned CLI inside the
Supervisor's isolated process with a connected socket and synthetic sender. It
checks successful JSONL and that an UNKNOWN sender result stops the process
without retrying. `AIAGENT_NTLINT_BRIDGE_FIXTURE` is accepted only in the test
profile; no production or development RPC exposes this file descriptor.

```sh
docker run --rm --read-only --network none --cap-add SYS_ADMIN \
  --security-opt seccomp=unconfined --security-opt apparmor=unconfined \
  --memory 2g --pids-limit 256 --tmpfs /tmp:exec,mode=1777,size=256m \
  -e AIAGENT_NTLINT_BRIDGE_FIXTURE=1 -e PYTHONDONTWRITEBYTECODE=1 \
  -e PYTHONPATH=/w/packages/domain/src:/w/packages/core/src:/w/packages/gateways/src:/w/packages/sandbox/src:/w/packages/development/src \
  --mount "type=bind,src=$PWD/backend,dst=/w,readonly" --workdir /w \
  codex-ntlint-supervisor-fixture python -m pytest -q --noconftest -p no:cacheprovider -c /dev/null tests/test_ntlint_bridge_cell.py
```

For the additional sender/Credential Broker/proxy fixture path, add
`/w/packages/mcp_adapter/src` to `PYTHONPATH` and set
`AIAGENT_NTLINT_BRIDGE_FULL=1`. The Supervisor fixture installs its Python
dependencies at image build time; it is not a production image. Its authority, permit issuer, Provider and
credential are synthetic. The fixture also runs the bridge through a ticket-bound
MAC/nonce channel over a local socketpair, with an in-memory one-shot consumer.
The fixture explicitly allows plaintext socketpairs in the test profile. The
client and execution dispatcher otherwise require mutually authenticated TLS,
verified peer certificates and client hostname checking. A local TLS test
covers the handshake; cross-VM certificate provisioning and deployment remain
unwired. Canonical approval and budget enforcement are also still required.
