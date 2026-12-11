# Kanaria Native ASR 最終受入レポート（R11 Executive Final Acceptance Report）

- **最終判定（Verdict）**: **`R11_CODE_ACCEPTED_WITH_EXTERNAL_GATES`**（全 12 件 P1/P2 クローズ、独立再監査 3/3 `PASS_0_P0_P1_P2`、GitHub Actions CI **22/22 PASS**（実 Docker `docker-asr-product-e2e` 含む）。残外部ゲートは ARM64 実機・日本語 WER 評価・メンテナ Approve のみ）
- **対象 PR**: `#175`（Draft）
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **origin/main マージ取り込み**: PR `#172`（`fbe044d5`）→ 統合 HEAD `6543ca616085341728547f4cae7e5ae559479335`
- **Final Code HEAD（R11 Round 2 検証済み）**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **受入判定日**: `2026-12-11`

## 1. エグゼクティブサマリー

Kanaria Native ASR 統合プロジェクトは、Wave 0〜10 の初期実装に続き、**R11 プロダクションハードニング・再設計（Stage A〜F）** を完了しました。API から独立 Python ASR ワーカー（dedicated Python ASR worker）への HMAC-SHA256 認証付き RPC 配線、既存マルチモーダルパイプラインおよびエージェントランタイムへの音声・動画 9 形式統合、共有 Silero VAD ライフサイクル管理、エンドツーエンド Admission Control、非同期ジョブ/進捗/キャンセル API、および実 Docker コンテナによるプロダクト E2E CI（`docker-asr-product-e2e`）をすべて整備しています。

R11 外部レビューで指摘された **P1（7 件）+ P2（5 件）= 計 12 件および 7-F ハードニング項目は 12/12 `CLOSED`**、さらに Stage F Round 1 の 20 件を `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82` で全件是正した上で、**Stage F Round 2 独立再監査で 3/3 レビュアー `PASS_0_P0_P1_P2`（P0 = 0 / P1 = 0 / P2 = 0）** を達成しました。

## 2. R11 実施・検証サマリー

| 領域 | 実施内容 | 状態 |
| --- | --- | --- |
| **R11 外部指摘是正（12/12 + 7-F）** | `P1-01`〜`P1-07`（7 件）、`P2-01`〜`P2-05`（5 件）、`7-F` ハードニング全項目を実装・回帰テスト化 | **12/12 CLOSED** |
| **Stage F Round 1 → Round 2 独立再監査** | `f6b669c1` に対する Reviewer A / B / C の計 20 件（`R11-A-01..07`, `B-01..08`, `R11-C-01..05`）を `b0d28c86` で全件是正し再監査 | **3/3 `PASS_0_P0_P1_P2`** |
| **origin/main 最新同期** | `origin/main`（PR `#172` `fbe044d5`）を `6543ca616085341728547f4cae7e5ae559479335` へ競合なく統合 | **完了** |
| **GitHub Actions CI & Docker E2E** | `a1d310d2335bfcd850233a7910a78d67df616dc3` 上の全必須 CI **22/22 PASS** + `docker-asr-product-e2e`（Run `48727760611`, `4m40s`, cgroup peak `459.0 MiB / 768 MiB`） | **PASS（22/22）** |

## 3. 主要検証メトリクス（Final Code HEAD `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`）

| 指標 | 実測値 / 結果 | 判定 |
| --- | --- | --- |
| **R11 P1 + P2 外部指摘クローズ率** | **12 / 12 CLOSED**（P1: 7/7、P2: 5/5 + 7-F） | 合格 |
| **Stage F Round 2 独立再監査（A / B / C）** | **3 / 3 `PASS_0_P0_P1_P2`**（残存 P0/P1/P2 = 0） | 合格 |
| **Ruff Format / Lint** | `ruff format --check` 0 diffs / `ruff check` 0 errors | 合格 |
| **Mypy Strict（18 ソースファイル）** | `uv run mypy --strict` **0 errors** | 合格 |
| **ASR + マルチモーダル全テスト（実モデル含む）** | **120 passed, 14 skipped, 0 failed in 8.38s**（`test_kanaria_asr.py` 46/46、実 ONNX 2/2、`TestStageFRegressions` 6/6） | 合格 |
| **Python-First 静的契約監査** | `PASS python-first static audit: triggered=77 ledger=78 A=39 B=35 C=9` | 合格 |
| **マルチプロセス RPC E2E & フェイルオーバー** | `API_PID != WORKER_PID` 疎通・停止時 `503 WORKER_UNAVAILABLE`・自動復旧 | 合格 |
| **100 回連続 VAD + ASR ソーク** | メモリドリフト **`+0.00 MiB`**、`active_sessions == 0`、`refcount == 0` | 合格 |
| **推論速度 / メモリ（Wave 8 実測ベースライン）** | RTF `0.0485`〜`0.0971`、アイドルアンロード後 RSS `74.20 MiB`、既存 7 イメージ増加 `0 B` | 合格 |
| **GitHub Actions CI（`a1d310d2`）** | 全 6 ワークフロー **22/22 PASS, 0 FAIL**（`docker-asr-product-e2e` 含む） | **PASS** |

## 4. マージ・本番昇格チェックリスト

- [ ] **Gate A（マージ前必須）**: `a1d310d2335bfcd850233a7910a78d67df616dc3` 上の必須 GitHub Actions CI + `docker-asr-product-e2e` **22/22 PASS 達成済み**。残るはメンテナ Approve（Draft 解除・`main` マージ前必須）
- [ ] **Gate B（本番昇格前）**: ARM64（`aarch64`）実機ハードウェアベンチマーク
- [ ] **Gate C（本番昇格前）**: 複数話者日本語コーパスでの正式 WER / CER 評価（`asr-ja-bench` / `jacer`）
- [ ] **Gate D（本番昇格前）**: 本番規模ロードテスト & 低スペック実機 cgroup ティア別ソーク試験

## 5. 関連ドキュメント

- `09-docker-deployment-guide.md` — Docker & セルフホスティング導入ガイド
- `10-configuration-reference.md` — 完全設定リファレンス（環境変数・プリセット・動的設定）
- `11-security-review.md` — セキュリティレビュー & 脅威モデル
- `12-independent-review-reports.md` — 独立レビュー監査証跡（Wave 9 & R11 Stage F Round 1 / Round 2）
- `13-test-evidence.md` — 自動テスト・検証証跡
- `14-known-limitations.md` — 既知の制限事項
- `15-external-gates.md` — 外部ゲート一覧（R11 クローズ済み & 残存ゲート）

## R12 Real Docker Product E2E & Production Hardening Verification (`72e7f402` → `29fabbeb`)

- **R12 3/3 Independent Review PASS HEAD**: `8bc4d56cefe1ebc0bf1721adafe135beaa0305e3` (`PASS_0_P0_P1_P2` across Reviewers A, B, and C)
- **R12 Real Docker CI 12/12 PASS HEAD**: `72e7f4028530d796503047b984159b43b967c11d` ([Job `149858823871`](https://github.com/choko510/aiagent-md/actions/runs/48748678106/job/149858823871), `6m51s`, `12/12 PASS`)
- **R12 Final Code HEAD**: `29fabbeb86623ab930b3926bd33e7e704aae7dd3` (adds `APP_SCHEMA_VERSION = 68` + migration `0068` test alignment + `ruff format` fix)

### Production Defects Caught & Fixed by Real Docker CI
1. **Read-only model volume lock fallback (`232fa854`)**: `AsrModelManager._model_lock()` now falls back to `tempfile.gettempdir()/aiagent-asr-model-locks-<uid>/<digest>` when `/var/lib/aiagent/asr-models` is mounted `:ro` (`EROFS`/`EACCES`/`EPERM`). Covered by `test_r12_model_manager_supports_readonly_cache_dir`.
2. **Production API WebSocket runtime dependency (`b1757771`)**: Added `"websockets>=14.0"` to `backend/packages/api/pyproject.toml` (already pinned at `17.4` in `backend/uv.lock`) so `/v1/asr/realtime` works inside `aiagent/api`.
3. **PostgreSQL 16 `agent.mmi_artifacts` format constraint (`ce7aa635`, `29fabbeb`)**: Added reversible migration `0068_mmi_artifacts_audio_video_formats.{up,down}.sql` and bumped `APP_SCHEMA_VERSION = 68` so production PostgreSQL accepts `wav`, `mp3`, `m4a`, `flac`, `ogg`, `webm`, `mp4`, `mkv`, `mov` in `detected_format`.

### Real Docker Product E2E (`12/12 PASS`, `--cpus=1 --memory=768m --memory-swap=768m --read-only`)
- **Direct Worker RPC Probe**: Unauthenticated RPC rejected (`RpcAuthError`); 7.071s WAV transcribed in 1.4732s (`RTF 0.2083`); cgroup `current=466.4 MiB`, `peak=467.1 MiB`, `limit=768.0 MiB`; worker stop → `WORKER_UNAVAILABLE` (no in-process fallback); restart → recovered.
- **Step 01 (`verify_images_and_api_isolation`, 0.23s)**: PASS (`apiOnnxruntimeAbsent: true`).
- **Step 02 (`prepare_secrets_models_and_fixtures`, 2.34s)**: PASS (`sampleJaBytes: 316140`, `sampleLongStressSeconds: 180`).
- **Step 03 (`boot_pg_migrate_worker_and_api`, 27.35s)**: PASS (PG16 + `aiagent/migrate` + `aiagent/api` in `AIAGENT_PROFILE=production` + hardened `aiagent/asr` PID 1 `ready`).
- **Step 04 (`direct_rpc_auth_and_isolation_probe`, 0.79s)**: PASS (`unauthenticatedRpcRejected: true`, `apiContainerOnnxruntimeAbsent: true`).
- **Step 05 (`authenticated_audio_and_video_uploads`, 2.34s)**: PASS (`unauthenticatedStatus: 401`, `wavModelId: kanaria-v1.0-int8`, `wavDurationSeconds: 9.877`, `videoHasAudioTrack: true`, `silentVideoHasAudioTrack: false`).
- **Step 06 (`async_job_and_sse_progress`, 0.04s)**: PASS (`hasProgressFields: true`, `finalState: completed`).
- **Step 07 (`mid_flight_cancellation`, 0.11s)**: PASS (`cancelled: true`, `cancelling` → `cancelled`).
- **Step 08 (`websocket_realtime_streaming`, 1.06s)**: PASS (`eventCount: 4`: `session_started`, `speech_started`, `speech_ended`, `utterance_final`).
- **Step 09 (`production_multimodal_and_agent_attachment`, 0.16s)**: PASS (`audioParseStatus: succeeded`, `contextChunkCount: 1`; non-ASR `.csv` rejected with `403 POLICY_DENIED`).
- **Step 10 (`cross_tenant_access_denial`, 0.04s)**: PASS (`asrGetJob: 404`, `asrJobEvents: 404`, `asrCancelJob: 404`, `mmiGetArtifact: 403`, `mmiGetContext: 403`).
- **Step 11 (`worker_crash_and_recovery`, 8.25s)**: PASS (`whileDownStatus: 503`, `postCrashJobState: failed`, `postCrashErrorCode: WORKER_RESTARTED`, `postCrashRetryable: true`, `recoveryStatus: 200`).
- **Step 12 (`low_memory_768m_1vcpu_stress`, 13.78s)**: PASS (`longAudioSeconds: 180`, `burstStatuses: [202, 202]`, cgroup `memory.current = 379,764,736 B` (`362.17 MiB`), **`memory.peak = 501,161,984 B` (`477.95 MiB`, `290.05 MiB` headroom below `768 MiB`)**, `memory.max = 805,306,368 B`, **`oom = 0`, `oom_kill = 0`**).

### Local Long-Form Low-Memory Benchmark (`tachibana.ogg`, `391.94 s`, 96 segments, 1,751 chars)
- Pre-R12 (R11): Peak `VmHWM = 769.33 MiB` (exceeded `768 MiB`)
- R12 1 vCPU (`taskset -c 0`): Peak `VmHWM = 546.55 MiB` (`221.45 MiB` headroom), Post-Job `VmRSS = 403.62 MiB`, Wall `43.80 s`, `RTF = 0.1118`
- R12 2 vCPU (`taskset -c 0,1`): Peak `VmHWM = 562.43 MiB` (`205.57 MiB` headroom), Post-Job `VmRSS = 404.76 MiB`, Wall `43.93 s`, `RTF = 0.1121`
