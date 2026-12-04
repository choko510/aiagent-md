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
Python repository/branch per source worker and only paths in an existing,
operator-approved fixed dry-run proposal for the active Run. It does not create
approvals or a Run on the user's behalf. A missing, expired, revoked or
mismatched binding, proposal, recipe or worker is reported as unavailable.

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
Then select the project and committed cycle in Development, select the approved
test files, and run dry-run. The history reader currently requires the original
Run lease to remain current; it is not a durable post-Run history service.

These Unix-socket development components require external isolation; a shared
kernel setup is **development only**, not production VM attestation. Live
Provider scanning remains unavailable. The API fixture uses a synthetic Git
repository, test keys and a test-only peer-UID override; it is not a production
isolation or real Provider test.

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
result with a test key. Scan registration is enabled only by an explicit
test-profile fixture setting; the default Broker rejects it. The sender,
approvals and reviewers are synthetic. This is not real Provider egress or a
production VM.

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
