# Kanaria Native ASR CPU・メモリ実測ベンチマークレポート (Wave 8 + R11)

- **検証対象コミット (HEAD)**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **基準コミット (Base SHA / `origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **関連 PR**: `#175`
- **更新日**: `2026-12-11`

本レポートのすべての数値は、実機 CPU 環境（実モデル `kanaria-v1.0-int8` 273.72 MiB + `silero-vad-v6.3` 2.10 MiB、SHA-256 検証 `is_valid=True`）で実測した検証データのみに基づいている。未計測の環境については External Gate として明確に分離して記載する。

## 1. 計測環境

- **CPU**: 2 vCPU (`Intel Xeon Platinum 8481C`, `x86_64`) ※1 vCPU 比較は `taskset -c 0` でピンニング計測
- **メモリ**: `7.8 GiB RAM`
- **OS / ランタイム**: Linux (`x86_64`), Python + `onnxruntime` (`CPUExecutionProvider`) + `numpy` + `ffmpeg`
- **モデル**: `kanaria-v1.0-int8` (`273.72 MiB`) + `silero-vad-v6.3` (`2.10 MiB`)、SHA-256 検証 `is_valid=True`
- **GPU**: なし（CPU のみ）

## 2. R11 マルチプロセス API → HMAC-SHA256 RPC → Isolated ASR Worker 実測

Product API (`API_PID != WORKER_PID`) から HMAC-SHA256 認証付き RPC 経由で **dedicated Python ASR worker** を呼び出す本番相当構成で実測した。

### 2.1 プロセス分離・認証・メトリクス検証

- API プロセス内で `"onnxruntime" in sys.modules` は全フェーズを通じて **`False`**（ゼロ遅延ロード・ゼロ推論依存）。
- ワーカー `/metrics` にて `jobs_submitted=21`, `jobs_completed=21` を確認。
- 誤った RPC 鍵によるリクエストは fail-closed で拒否され、`WORKER_UNAVAILABLE` を返却（インプロセスフォールバックなし）。

### 2.2 API 対 Worker のライフサイクル `VmRSS` / `VmHWM`

| フェーズ | API `VmRSS` / `VmHWM` | Worker `VmRSS` / `VmHWM` | 補足 |
| :--- | ---: | ---: | :--- |
| ロード前ベースライン | `45.91 / 45.91 MiB` | `46.71 / 46.71 MiB` | API は `onnxruntime` 未 import |
| コールドロード (`load()`) | `46.05 / 46.05 MiB` | `387.88 / 521.73 MiB` | Worker コールドロード時間 `1.186 s` |
| 10 秒音声推論後 | `46.39 / 47.76 MiB` | `393.52 / 521.73 MiB` | API 側メモリ増加は `+0.48 MiB` のみ |
| `unload()` + `malloc_trim(0)` 後 | `47.43 / 47.76 MiB` | `105.78 / 521.73 MiB` | Worker 側 `287.74 MiB` 回収 |

### 2.3 RPC 輸送オーバーヘッドと動画 E2E (Worker RPC 経由)

| 計測項目 | 実測値 | 補足 |
| :--- | :--- | :--- |
| 直接ローカル推論中央値 (`tachibana_10s_16k.wav`, warm `low_resource` 1t) | `0.572 s` | インプロセス基準 |
| Worker RPC 経由推論中央値 (`tachibana_10s_16k.wav`, warm `low_resource` 1t) | `0.634 s` | 1 MiB チャンク転送＋HMAC-SHA256 認証込み |
| **正味 RPC 輸送オーバーヘッド** | **`+62 ms` (`+10.8%`)** | 実運用上十分小さいオーバーヘッド |
| 動画 E2E: `tachibana_10s.mp4` (Worker RPC) | `0.841 s` | `hasAudioTrack=True`, `4` セグメント |
| 動画 E2E: `silent_3s.mp4` (Worker RPC) | `0.106 s` | `hasAudioTrack=False`, `text=""`（正常終了） |

## 3. ウォーム RTF 比較（R11 前後および 1 vCPU ピンニング）

対象音声: `tachibana_{1,10,60}s_16k.wav`（Greedy デコード）。

| 条件 / プリセット | 1s RTF (処理時間) | 10s RTF (処理時間) | 60s RTF (処理時間) | R11 前 (Wave 8) 基準 |
| :--- | :--- | :--- | :--- | :--- |
| **2 vCPU `low_resource` (1t, Greedy)** | `0.0710` (`0.0710 s`) | `0.0419` (`0.4191 s`) | `0.0681` (`4.0835 s`) | `0.0810` / `0.0485` / `0.0728` |
| **2 vCPU `balanced` (明示 `encoder_threads=2`, Greedy)** | `0.2136` | `0.0919` | `0.1144` | — |
| **1 vCPU (`taskset -c 0`) `low_resource` (1t, Greedy)** | `0.0737` (`0.0737 s`) | `0.0449` (`0.4492 s`) | `0.0822` (`4.9335 s`) | — |

> 2 vCPU 環境でも `encoder_threads=1` (`low_resource`) が最も高い CPU 効率・最速 RTF (`0.0419`〜`0.0710`) を示しており、1 vCPU 制約下でも `0.0449`〜`0.0822` と劣化幅が極めて小さい。

## 4. 長尺音声・リアルタイム・100 回連続ソーク検証 (R11)

### 4.1 長尺 OGG 文字起こし (`tachibana.ogg`, `391.94 s` / `6.53 分`)
- **構成**: FFmpeg ストリーミング + `SharedSileroVadModel` (Silero VAD v6.3) + Kanaria INT8 (`low_resource`)
- **発話セグメント数**: `96` 発話 / 出力文字数 `1,751` 文字
- **ウォール時間**: `21.769 s`（**全体 RTF `0.0555`**、R11 前 Wave 8 の `0.0971` から大幅短縮）
- **ピーク `VmHWM` / 終了時 `VmRSS`**: `769.33 MiB` / `468.98 MiB`

### 4.2 リアルタイム発話完了レイテンシ (`nihongo_16k.wav`, 5 回計測)
- **計測値**: `[160.30, 213.31, 190.14, 207.71, 191.51] ms`
- **中央値**: **`191.51 ms`**（R11 前 Wave 8 の `233.60 ms` から改善）

### 4.3 100 回連続 実 VAD + ASR ソーク試験（リーク・参照カウント検証）
- **認識精度一致**: **`100/100`** が `"日本語"` と完全一致
- **RSS 推移 (`VmRSS`)**: Run #10 `528.75 MiB` → Run #50 `528.75 MiB` → Run #100 `528.75 MiB`（**ドリフト `+0.00 MiB`**）
- **リソース解放整合性**: 試験終了後に `shared_vad.active_sessions == 0`、`get_refcount("silero-vad-v6.3") == 0`、かつ `delete_model("silero-vad-v6.3") == True` を確認

## 5. Wave 8 基準値（参考：初回ダウンロード・60 分ストリーミング・HTTP 共存性）

| 計測項目 | 実測値 | 備考 |
| :--- | :--- | :--- |
| `kanaria-v1.0-int8` 初回ダウンロード | `5.925 s` / `273.72 MiB` | SHA-256 検証＋原子置換込み |
| `silero-vad-v6.3` 初回ダウンロード | `0.794 s` / `2.10 MiB` | 合計キャッシュ容量 `275.82 MiB` |
| 60 分 (`3,600 s`) ストリーミング RSS 推移 | `518.44 MiB` → `518.64 MiB` | `180` 発話、ドリフト `+0.20 MiB` (`+0.04%`) |
| 60 秒 ASR 実行中の HTTP `/health` 共存応答 (50 req) | 成功率 `100%` | p50 `0.85 ms` / p95 `4.77 ms` / max `31.93 ms` |

## 6. External Gates（未計測環境・今後の外部検証項目）

以下の環境条件での物理ティアソークテストおよびアーキテクチャ別ベンチマークは、本計測環境の範囲外であり **External Gates** として別途追跡する。

- 物理ティア別ソークテスト: `1 vCPU / 2 GiB RAM`、`2 vCPU / 4 GiB RAM`、`4 vCPU / 8 GiB RAM` 各制約コンテナでの長時間連続稼働試験
- `linux/arm64`（AWS Graviton / Apple Silicon Linux コンテナ等）での RTF・RSS 実測

## Real Docker Container CI Measurement (`docker-asr-product-e2e`)

GitHub Actions `ubuntu-24.04` ランナー上（Run `48727760611` / Job `149789489168` @ `a1d310d2335bfcd850233a7910a78d67df616dc3`）で実 Docker イメージをビルド・実行した計測結果:

| 項目 | 実測値 |
| :--- | :--- |
| `aiagent/api:ci` イメージサイズ | `618 MB`（`onnxruntime` 未インストール・未ロード確認済み） |
| `aiagent/asr:ci` イメージサイズ | `745 MB`（`--read-only --cap-drop=ALL --cpus=2 --memory=768m`） |
| モデル SHA-256 検証 | `kanaria-v1.0-int8` + `silero-vad-v6.3` 検証通過 |
| 未認証 RPC 拒否 | `RpcAuthError` により即座に拒否 |
| 実日本語音声 RPC 文字起こし（`7.071 s` WAV） | `processing_seconds=1.0523 s`, `rtf=0.1488`, `model_id=kanaria-v1.0-int8`, `untrusted_data=true` |
| `asr-worker` 実 cgroup v2 メモリ使用量 | `memory.current=458.4 MiB`, **`memory.peak=459.0 MiB`**（上限 `768.0 MiB` 内に十分収束） |
| ワーカー停止時フェイルクローズ | `WORKER_UNAVAILABLE` を返却（API プロセス内フォールバックなし） |
| ワーカー再起動後リカバリ | `status=ready` 復帰後、文字起こし成功を確認 |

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
