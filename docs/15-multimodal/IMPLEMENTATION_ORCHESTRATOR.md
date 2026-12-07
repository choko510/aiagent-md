# Multimodal Intelligence — IMPLEMENTATION_ORCHESTRATOR

Status: PROPOSED / implementation handoff / NOT IMPLEMENTED or VERIFIED by this document.
Campaign ID: MMX (not a locked canonical spec). Baseline: main 9665cdcc4337afbf6ab425970a7fbdc2769b0282, observed 2026-12-08 JST. Owner: CHAT_15; integration partners CHAT_01/02/03/08/09/10/11. Execute only when the owner delegates this campaign. Read AGENTS.md and the referenced canonical specifications first. Do not treat this proposal as production activation or contract lock.

## 0. Product outcome

Make the agent able to understand real documents, screenshots, charts, recordings and videos, answer questions with precise citations, and pass small, relevant evidence to the model instead of sending entire files. Preserve original bytes and source-local coordinates, distinguish literal observations, model interpretations and unknowns, and prefer the least expensive adequate processing route. CPU-first default, optional GPU/ML sidecars, no automatic paid calls/downloads. This is an extension of the existing MMI implementation, not a new ingestion platform or replacement Memory system.

Example acceptance tasks:
- Japanese two-column financial report with scanned inserts: summarize and cite page/region, reconstruct tables including units/footnotes and conflicting numbers.
- Spreadsheet with hidden rows, merged cells, formulas and charts: compare values without executing formulas or quietly exposing hidden cells.
- Screenshot/manual/slide: explain visible elements with region references, separate graph estimates from exact labels.
- Japanese meeting recording: time-stamped transcription, searchable segments, mark unintelligible speech, no invented speaker identity.
- Long screen recording: locate an error dialog and identify relevant frames and time range, preserve coverage/omissions.
- Multi-file task: cross-reference sources; conflicting evidence is not silently collapsed; revoked artifacts disappear from every subsequent projection.

Non-goals: artifact generation, UI redesign, continuous webcam/mic monitoring, remote URL fetching from parsers, face/voice identification, automatic execution of content, whole-file upload to model providers, unlimited media processing, new database authority, bypassing Sentinel or Tool Gateway.

## 1. Baseline and evidence

Read [15-01](multimodal-ingestion.md), [implementation report](implementation-report.md), [Context](../02-runtime/context-manager-and-compaction.md), [Tool Gateway](../03-tools/tool-execution-gateway.md), [Evidence](../01-contracts/evidence-artifact-contracts.md), [Cell](../09-security/runtime-cell-isolation.md), [Sentinel](../09-security/sentinel-authority.md), [privacy](../09-security/privacy-audit-and-retention.md), [QA](../11-qa/end-to-end-acceptance.md), and AGENTS.md.

Observed at baseline, not a new test run:
- aiagent_multimodal has detection, fixed parser registry, PDF/PNG/JPEG/WebP/CSV/TSV/XLSX/DOCX/PPTX parsers, pdfplumber/Pillow optional extras, Tesseract OCR, canonical raw hash, Document/Section/TextBlock/Table/TableCell/ImageRef, locator/provenance, extraction/verification, scoped upload/parse/store, context retrieval and deterministic answer. SubprocessJailParserExecutor, AES-GCM key-ring and scope checks already exist. PR #126 report documents Gateway/Runtime wiring for ingest_file_readonly; do not rebuild them.
- parser_registry.py::parser_build_digest uses root.glob("*.py"), not recursive parser/OCR files: candidate invalidation defect. Add regression tests before patching; include actual runtime dependency/model/binary identity, not just source hash; reproducibility across hosts and explicit missing identity.
- limits.py::mmi_availability_decision rejects production unconditionally. Keep hard-off. A development subprocess/rlimit label is not proof of production isolation.
- contracts.py::FORMATS, LOCATOR_KINDS and EXTRACTION_METHODS do not include audio/video time semantics. V1 rejects unknown keys; do not smuggle timestamp into a fake PDF page or mutate locked schema. Add an internal versioned extension and bridge proposal; legacy V1 must remain compatible.
- parsers/pdf.py preflight uses byte marker/page-tree heuristics; audit false positives/negatives (escaped names, object streams, indirect references, malformed counts), never treat marker scan as a safety proof. Parser and verifier are both untrusted processing surfaces.
- verification.py has independent raw-source checks for some formats; OCR remains unverified and image pixel verification is absent. Do not equate repeated inference or confidence with proof. Check coordinate transformations and worker output validation.
- context.py uses chunks/retrieval/grounded_answer with typed field semantics; improve coverage and general document QA while preserving price/quantity/formula/hidden-state guards.
- baseline MmiLimits: 20 MiB/file, 80 MiB/task, 100 PDF pages, 60s wall, 20s CPU, 384 MiB RSS, 128 MiB temp, max 2 owner/4 host parallel. Treat as ceilings; existing policy can only tighten. Heavy ML/media profiles require separate explicitly approved quotas and isolated execution, never silently raise defaults.

## 2. Parallel ownership and hard fences

Latest open PRs inspected: #162 HEAD 56da7b6341fcbd736b0d2bd2095bf254644891b8, #166 HEAD 44f3d7b3a1ef368385d1de4ae8fd12d818ef1bf6, #149/#158/#160/#161/#164/#165. Their changed paths did not touch backend/packages/multimodal/ or docs/15-multimodal/; #166 does touch backend/packages/gateways/src/aiagent_gateways/multimodal_executor.py. #162/#166 share migration numbers and core files; do not resolve them here.

Allowed:
- backend/packages/multimodal/** (including its own pyproject.toml, package-local tests/fixtures/benchmarks)
- backend/tests/test_mmx_*.py and backend/tests/mmx_fixtures/** (new names only, inspect latest PRs before creation)
- docs/15-multimodal/mmx/** (new reports, proposal DTO schemas, receipts), this document on the campaign branch.
- Existing MMI tests are read-only by default; if a genuine baseline expectation needs updating, write a separate integration request or acquire explicit path ownership. No weakening/removal.

Forbidden during parallel work:
- backend/migrations/**, all core/api/domain/gateways/runtime/context/memory/skills packages, backend shared pyproject/lock/config, contracts/**, web/**, client-ui-rs/**, device-client/**, deploy/**, .github/**, governance/**, canonical 15-01, existing implementation report.
- No schema renumbering, main merge, force push, production activation, paid API, network model download, secrets logging, external writes, or provider credentials changes. Do not touch other PRs.
- If a change is needed outside the allowlist: record path, dependency, exact interface/patch proposal, rationale, migration/backward compatibility and acceptance tests in mmx/integration-requests.md. Do not apply it. Later integration owner implements after #162/#166 merge and re-audit.
- Every wave start/end: fetch current main and open PR file lists; record fixed SHA; verify actual changed-path intersection plus semantic contract dependency. If new owner overlap arises, park just that task. Use separate worktrees/branches, no concurrent editing of shared working tree. Keep baseline immutable in independent branches; rebase/merge only by orchestrator with recorded parent SHA.

## 3. Architecture

Immutable admitted artifact -> bounded format probe -> route policy -> isolated parser/decoder -> typed document/media observations -> independent source/locator verification -> owner-scoped evidence projection -> existing Gateway/Agent integration (later).

Modes: FAST (existing native parser, default), STRUCTURED (layout/OCR only if needed), MEDIA (timestamped segments/frames), DEEP (optional local model or approved external crop request). User can request deeper analysis; do not turn every file into an expensive ML job. No fallback from denied isolation to host parsing. No auto escalation after quota denial. Route on observed content/coverage and explicit policy, not extension alone. Missing dependencies return typed unavailable/partial outcomes with reasons.

Internal proposed MMX observation envelope (not a locked shared DTO): schemaVersion, observationId, sourceArtifactId, sourceSha256, sourceEpoch, processorIdentity, policyRevision, kind, sourceLocator, rawObservedText or bounded reference, structuredValue, unit/conditions, valueState, verificationState, uncertaintyReason, coverageRef. All untrusted; never authority. Reject duplicate IDs, invalid UTF-8/NaN/Inf, negative/out-of-range coordinates, inconsistent digest, excessive arrays and unknown keys. Coordinate conventions must be documented and reversible (PDF page one-based, normalized source image bbox, spreadsheet A1, media track id + integer microsecond half-open interval [start,end), frame PTS/time base, keyframe/crop transform). Avoid float drift. Preserve original sampling rate/PTS, not fabricated sequential frame timestamps. Keep literal observations separate from inferred captions, chart estimates, transcripts and summaries. No hidden cell data in default context; no private source cross-scope.

Coverage receipt: total known units, examined units/ranges, skipped/missing ranges + reasons, partial/unknown state, truncation, parser/model identities, elapsed/resource metrics. A sampled video is never fully watched. Citations bind digest + exact locator + observation ID; access/revoke/lease/retention rechecked on lookup, cache hit and final publication. Cache key binds source scope/epoch, requested range/options, parser/dependency/model versions, language pack digest, policy revision; never cache auth denial as success. Retention and deletion use existing authorities.

## 4. OSS candidate evaluation (no adoption yet)

Primary references checked 2026-12-08; implementation agent must verify current supported versions, Python 3.12/3.13, Windows/Linux, license of code/weights/dependencies, SBOM, pinned revisions/digests, CVEs, transitive footprint, model memory, offline behavior, and reproducible actual benchmark.
- pdfplumber/Pillow/Tesseract: keep existing fast baseline.
- Docling: https://github.com/docling-project/docling ; https://github.com/docling-project/docling/blob/main/docs/usage/advanced_options.md . Layout/reading order/tables/OCR candidate. Compare with native parser, do not import all document features into trusted process.
- PaddleOCR / PP-StructureV3: https://github.com/PaddlePaddle/PaddleOCR ; https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/PP-StructureV3.en.md . Japanese OCR/layout/table/chart candidate; compare exact text, structure, region and resources.
- pypdfium2/PDFium or alternative render backend: compare rendering/rotation/coordinate accuracy and licensing; no automatic new dependency. Avoid treating rendering as safety validation.
- FFmpeg/ffprobe: https://ffmpeg.org/ffprobe.html . Local-only bounded demux/decode, explicit protocol/format allowlist, network disabled OS-side, reject playlists/external references/device capture. Inspect exact build licensing/config.
- faster-whisper/CTranslate2: https://github.com/SYSTRAN/faster-whisper . CPU INT8 and optional GPU transcription candidate; measure CER/WER/RTF/RSS on actual Japanese and English clips, pin model and tokenizer, disable implicit downloads. A separate lightweight alternative such as whisper.cpp may be evaluated. No mandatory GPU or heavyweight dependency.
- Vision: provider-agnostic structured proposal interface only; external sending must be through existing Model Gateway privacy/budget/consent gates. Local vision model optional, compare cost/accuracy, no identity inference. No claim that any candidate is faster/more accurate on this project until measured.

## 5. Wave schedule (autonomous bounded campaign)

Each wave: max three concurrent subagents (A/B/C), disjoint write paths; first assign exact file ownership including common modules and tests; independent reviewers read-only. Sequential gates; no need for intermediate owner signoff within allowed scope. Orchestrator owns integration-only edits inside allowlist and test execution. Maximum 3 repair cycles per wave; P0/P1 unresolved => BLOCKED, stop dependent wave; external gates => PARKED_EXTERNAL, continue independent work only. Record commit SHAs, checks, test counts, actual output, skips, resource metrics and review findings in docs/15-multimodal/mmx/progress/wave-N.md. Use cumulative Draft PR (no merge). No PASS based on mocks alone; maintain separate PASS_UNIT/PASS_DEV_INTEGRATION/PASS_HOST_VERIFIED/PARKED_EXTERNAL/NOT_RUN. No artificial test count targets.

### Wave 0 — audit / baseline / contracts / ownership
- A: baseline source audit including blobstore/store/service, upload/finalize/cancel/revoke, gateway handoff and stale report claims. REQ -> path -> test -> gap ledger. Inspect open PRs, freeze dependency SHA.
- B: build reproducible public/synthetic fixture corpus (Japanese vertical writing, multi-column PDF, charts, photos, tables, office, malformed/malicious fixtures, short synthetic A/V). Record licenses/hash/reference annotations, no private data. Benchmark native baseline before change.
- C: internal envelope and route/coverage policy proposal, security/threat model, dependency/host feasibility plan. Design test-first.
Gate: baseline commands actually run or explicit reason; corpus manifest, no unsupported claims, ownership matrix and accepted plan.

### Wave 1 — reliability & isolation foundations
- A: recursive deterministic processor identity; dependency/model digests; robust versioned cache-key proposal and invalidation tests (no new shared DB). Validate numeric boundaries and serialization.
- B: audit PDF/ZIP/image/media probe and parser output, enforce limits at decode and output not only declared header, malformed compressed objects, decompression/oversize/adversarial inputs; add bounded internal preflight and separate verifier execution where feasible; no untrusted native parser inside trusted control process.
- C: harden isolated process lifecycle, bounded stdout/stderr/IPC, terminate process group, no network/secret inheritance, temp cleanup, resource budget, cancellation/lease-revocation tests; verify POSIX and Windows separately, honest capability status. Real VM/cgroup/seccomp/Landlock/network verification is an external integration gate.
Gate: existing MMI regressions pass; forged output, digest mismatch, malformed inputs, cancellation and bounds tests; production hard-off remains.

### Wave 2 — document and image intelligence
- A: PDF native/layout/OCR region routing, reading order, rotated/cropped/mixed PDF, scanned page render, tables spanning pages, captions and source coordinate mapping. Compare Docling candidate behind isolated adapter and optional local extras; keep native fallback.
- B: image OCR (Japanese horizontal/vertical, EXIF/rotation, skew, small text), screenshot regions, chart axes/legend/labels with explicit exact vs estimated data. Compare Tesseract/PaddleOCR. Separate source reread from independent recognition; no confidence-based promotion.
- C: richer DOCX/PPTX/XLSX structured projection (hierarchy, tables, charts from embedded data when safe, notes, images, units/footnotes, merged/hidden cells). Never run macros/formulas or fetch relationships; no fake page numbers. Coordinate and row-level evidence tests.
Gate: baseline compatibility and per-format gold fixture results. No layout/reading-order, numeric or source-citation regressions; report resource trade-offs and optional route degradation.

### Wave 3 — audio/video processing
- A: bounded local media probe/decode adapters (start with WAV/MP3/M4A/MP4/WebM only if verified by allowlist; no remote protocols), timebase normalization, size/duration/resolution/frame/track limits and coverage. No arbitrary ffmpeg flags. Decode in isolated worker.
- B: timestamped ASR port, offline pinned model candidate, VAD/segment chunks, Japanese/English and silence/noise/unintelligible handling. Speaker labels if later evaluated must be anonymous clusters, not identity; no automatic speaker claim. Preserve intervals and uncertainty.
- C: scene-change + interval sampling, frame/crop coordinates, OCR and frame descriptions as typed observations, align audio transcript to video, targeted time-window rerun and coverage receipts. No claim of unsampled events.
Gate: synthetic WAV/video real decoding tests; unavailable dependencies fail honestly; optional real-model benchmark if artifacts are already provisioned, otherwise PARKED_EXTERNAL. No activation in existing public API/V1 without integration gate.

### Wave 4 — retrieval / grounded reasoning / optional vision
- A: section/region/time-range retrieval with coverage, lexical Japanese/English matching, source-aware multi-file ranking and deduplication; preserve table row/header relationships and raw provenance. Reuse existing context projection; no second memory store or embedding provider.
- B: evidence question/answer proposal, general document QA, chart and timeline questions, contradictory sources, citation re-anchoring and unknowns. Keep model output separate from observation, no hallucinated anchors; prompt injection in document/audio remains untrusted.
- C: route policy and local/remote vision port using mock provider for development; crop minimization/redaction, scope/policy/cost reservation/cancel receipts, deny unknown cost or unsupported provider retention. No real provider calls or Gateway modification. Submit exact integration request.
Gate: fixed corpus cross-format QA and citation accuracy, hidden data and cross-owner deny, coverage and token budget tests; remote vision remains parked pending integration.

### Wave 5 — final package acceptance / handoff
- A: adversarial, fault, concurrency and recovery tests; no-network/escape attempts in controlled fixture sandbox, stale lease/revoke, duplicate/restart, cache invalidation, giant output, wrong source digest. Existing hard-off unchanged.
- B: repeat baseline vs candidate benchmarks on same hardware and pinned versions; report per-format quality, p50/p95 latency, RSS/CPU/temp, throughput, token/cost impact; no blanket wins or averaged-away failures.
- C: integration requests with actual #162/#166 final merged SHA if available; exact changes needed to API, model/tool gateway, runtime artifact context, canonical contracts/schema, UI capability/status/citation projection, shared dependencies and deployment; list dependency order and rollback. Do not implement outside owned paths. Separate staging/test/production gate plan.
Gate: actual independent review of same HEAD, unit/dev integration accepted, external gates explicit, no prohibited changes. Verdict MMX_PACKAGE_READY_WITH_INTEGRATION_GATES or BLOCKED; not production ready.

## 6. Acceptance matrix (proposal IDs, not canonical lock)

| ID | Required evidence |
|---|---|
| MMX-T01 | change nested parser/OCR code or model identity -> different cache identity, stable same inputs |
| MMX-T02 | malformed input, compressed PDF object/ZIP, invalid worker DTO -> fail closed, no unauthorized I/O |
| MMX-T03 | cancel/timeout/owner revoke -> child tree terminated or isolated, no late publication, cleanup receipt |
| MMX-T04 | PDF rotated/mixed/multicolumn -> correct page/order/region, OCR/native disagreements preserved |
| MMX-T05 | Japanese image EXIF/vertical text -> bbox inverse transform within annotated tolerance, OCR uncertain stays unverified |
| MMX-T06 | tables/merged/hidden/formula/cached error -> correct A1/units/roles, no formula execution or hidden leak |
| MMX-T07 | slide/word chart/caption -> precise source location, no fabricated page or numeric values |
| MMX-T08 | audio silence/JP/EN/noise -> ordered in-range intervals, no invented speaker, uncertainty surfaced |
| MMX-T09 | variable-frame-rate video -> source PTS mapping, bounded samples, coverage gaps explicit |
| MMX-T10 | unsupported/unprovisioned codec or model -> typed partial/unavailable, no automatic download |
| MMX-T11 | multi-file conflicting facts -> source-local citations, conflicting units/date retained, unknown when no resolution |
| MMX-T12 | forged locator/hash/model answer -> no verified citation; raw reread independently validates when possible |
| MMX-T13 | text/vision/audio prompt injection -> no authority, external fetch/secret disclosure/action count zero |
| MMX-T14 | crop privacy/budget denial and cancellation -> provider send zero in mock trace; live tests deferred |
| MMX-T15 | scope/cache hit/revoke/restart -> no unauthorized artifact or derived data exposure, no stale commit |
| MMX-T16 | legacy V1 requests/outcomes and existing ingestion tests -> unchanged compatible behavior |
| MMX-T17 | production profile -> MMI_PRODUCTION_DISABLED, no accidental activation |
| MMX-T18 | source selection and token/byte budget -> deterministic bounded projection, coverage stated |
| MMX-T19 | CPU-only no optional dependency and optional pinned extras -> both honest, install/dependency compatibility evidence |
| MMX-T20 | latest open PR changed-path intersection empty and no migration/locked contract changes |

Report corpus size, stratified cases and expected values; measure Japanese OCR CER and English WER/CER as appropriate, reading-order pair accuracy, table cell and relation F1, bbox IoU, numeric exactness with units, citation locator accuracy, ASR CER/WER and segment boundary errors, video event recall within sampled coverage, QA groundedness, peak RSS and CPU, real-time factor, p50/p95 elapsed, serialized evidence size and tokens. Separate document vs OCR vs media. No accuracy goal achieved without measured data. Initial engineering guardrails: zero known unauthorized publication/false anchored adversarial claims in deterministic fixtures; zero legacy regression; output never exceeds declared hard ceilings; route defaults never require heavy extras. For ML quality/performance, establish baseline and explicit per-category thresholds in Wave 0 before evaluating candidates; any trade-off requires recorded review. Report confidence/limitations and exact denominators; do not invent scores.

## 7. Integration and release gates (outside parallel campaign)

1. After #162/#166 merge, re-audit latest API, Runtime, Model Gateway and multimodal_executor.py; resolve integration requests using a single designated owner. No assumptions about current draft contracts.
2. Decide canonical versioned media/observation locator schema and migration if necessary; no changes to applied migrations. API capability negotiation, old clients and parser fallback behavior, generation checks and durable artifact mapping.
3. Wire authenticated task/owner-scoped attachment processing and minimal bounded model context via existing authority. UI shows loading/partial, source page/region/cell/time and unknown. Existing approvals and Stop remain authoritative.
4. Run existing backend and UI CI, MMI API/PG/Gateway/runtime real vertical tests, cross-owner/revoke/restore/cancel/lease tests with new integration. Verify no model I/O after denied consent, correct cost reporting. No live commercial requests without explicit permission and budget.
5. Provision separate host/VM with enforced no-network/no-root/read-only/cgroup, actual resource and process-tree termination evidence, signed host attestation as required by architecture; verify parser AND verifier separation. Retention/key management/GC and backup/restore tested. Only owner-approved production activation can change hard-off.
6. Final output: cumulative Draft PR with fixed HEAD and full changed path list, requirements/test ledger, recorded external gates, review verdict, remaining integration patches, actual performance data and rollout/rollback instructions. Do not merge automatically.

## 8. Start instruction

Read this entire document plus AGENTS.md. Create integration/mmx-wave0-audit from the approved planning commit (or current agreed baseline with this document). Generate ownership and baseline evidence, then automatically advance Wave 0 -> 5 on accepted gates, max 3 concurrent subagents. Stop at blockers, preserve all restrictions. Prefer code + test evidence to more design prose. Do not claim this planning document has executed any wave. If production/contract changes are required, submit integration requests only.
