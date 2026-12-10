# Kanaria Native ASR Docker & セルフホスティング導入ガイド

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **作成日**: `2026-12-11`

## 1. 概要と既存イメージへの影響

Kanaria Native ASR Worker は、既存の 7 つのデフォルト Docker イメージ（`api` / `runtime` / `gateways` / `sentinel` / `migrate` / `cell` / `all`）から完全に分離された **オプトイン専用イメージ**（`aiagent/asr`）として提供されます。

- **既存 7 イメージへのサイズ影響**: **0 B**（`deploy/docker/build.sh` のデフォルト実行ではビルドされず、`--with-asr` 指定時のみビルド）
- **ランタイム構成**: CPU 専用 ONNX Runtime + NumPy + 最小構成の `ffmpeg`（CUDA / GPU ランタイム・PyTorch・Playwright・モデル重みファイルはイメージ内に一切同梱しない）
- **マルチアーキテクチャ対応**: `linux/amd64` および `linux/arm64`（ベースイメージ: `python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90`）

## 2. コンテナ仕様（`Dockerfile.asr` / `compose.asr.yaml`）

| 項目 | 設定値 | 根拠ファイル |
| --- | --- | --- |
| イメージ名 | `${AIAGENT_IMAGE_PREFIX:-aiagent}/asr:${TAG:-dev}` | `deploy/compose/compose.asr.yaml` |
| エントリポイント | `python -m aiagent_multimodal.asr.worker` | `deploy/docker/Dockerfile.asr` |
| 待受ポート | `9110`（`AIAGENT_ASR_WORKER_PORT=9110`, `EXPOSE 9110`） | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| 接続ネットワーク | 内部ネットワーク `rpc`（外部公開ポートなし） | `deploy/compose/compose.asr.yaml` |
| 実行ユーザー | 非 root `10001:10001`（`aiagent`, `/usr/sbin/nologin`） | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| ハードニング | `read_only: true`, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `tmpfs: ["/tmp:size=64m,mode=1777"]` | `deploy/compose/compose.asr.yaml` |
| グレースフル停止 | `stop_grace_period: 30s`（`SIGTERM` / `SIGINT` でスケジューラを安全終了） | `deploy/compose/compose.asr.yaml` / `worker.py` |
| モデル永続化ボリューム | `asr_model_cache:/var/lib/aiagent/asr-models`（ボリューム名 `${AIAGENT_ASR_MODEL_VOLUME:-aiagent-asr-model-cache}`） | `deploy/compose/compose.asr.yaml` |
| メモリアリーナ抑制 | `MALLOC_ARENA_MAX=2` | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| BLAS / OpenMP 制御 | `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1` | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| ヘルスチェック | 15 秒間隔 / timeout 5 秒 / retries 6 / start_period 20 秒。`GET http://127.0.0.1:${AIAGENT_ASR_WORKER_PORT:-9110}/readyz` が HTTP 200 かつ `status` が `ready` / `model_not_downloaded` / `disabled` であれば正常判定 | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |

> **設計上のポイント**: `/readyz` が `model_not_downloaded` や `disabled` でも HTTP 200 を返す設計により、初回起動時にモデル未取得のままでもコンテナが無限再起動ループに陥りません。

## 3. ビルドおよび起動手順

### 3.1 オプトインビルド（`deploy/docker/build.sh`）

既存のビルドコマンドは変更不要です。ASR ワーカーを含めてビルドする場合のみ `--with-asr` を付与します。

```sh
# 既存 7 イメージ + ASR ワーカーをビルドし、エントリポイント検証を実行
sh deploy/docker/build.sh --with-asr --verify-entrypoints

# マルチアーキテクチャビルド例（ローカル検証）
sh deploy/docker/build.sh --with-asr --platform linux/amd64,linux/arm64
```

`--verify-entrypoints` では `asr` イメージに対して以下が自動検証されます（`deploy/docker/build.sh:136`）:
- `aiagent_multimodal.asr.worker` が import 可能であること
- `ffmpeg` が `PATH` 上に存在すること
- `torch` および `playwright` がインストールされていないこと

### 3.2 Docker Compose オーバーレイ起動

```sh
# 基本スタックに Kanaria ASR Worker オーバーレイを追加して起動
docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.asr.yaml up -d
```

## 4. 推奨リソースプロファイル

実測ベンチマークに基づき、ホストの CPU / メモリ規模に応じて以下のプロファイルを `.env` または環境変数で指定してください。**CFS スロットリングを防ぐため、`AIAGENT_ASR_ENCODER_THREADS * AIAGENT_ASR_MAX_CONCURRENCY <= AIAGENT_ASR_CPU_LIMIT` を必ず維持します**（`AsrConfig.from_env()` でも `encoder_threads <= max(1, avail_cpu // max_concurrency)` の自動クランプが行われます）。

| プロファイル | 対象ホスト | `AIAGENT_ASR_PRESET` | `AIAGENT_ASR_MEM_LIMIT` | `AIAGENT_ASR_CPU_LIMIT` | `ENCODER_THREADS` | `MAX_CONCURRENCY` | `IDLE_UNLOAD_SECONDS` | 備考 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Minimum** | 1 vCPU / 2 GiB | `low_resource` | `768m` | `1.0` | `1` | `1` | `60` | INT8 ピーク RSS が約 550–650 MiB のため、`512m` は長尺発話で OOM リスクあり。`768m` が安全下限 |
| **Low（既定）** | 2 vCPU / 4 GiB | `low_resource` | `768m` | `1.0` | `1` | `1` | `120` | `compose.asr.yaml` のデフォルト設定。共存ワークロードへの CPU/RAM 影響を最小化 |
| **Balanced（スループット重視）** | 2–4 vCPU / 4–8 GiB | `balanced` | `1536m` | `2.0` | `1` | `2` | `300` | `1 x 2 <= 2.0`。複数リクエストの同時処理向け |
| **Balanced（単発低遅延重視）** | 2–4 vCPU / 4–8 GiB | `balanced` | `1536m` | `2.0` | `2` | `1` | `300` | `2 x 1 <= 2.0`。単一リクエストのレイテンシ短縮向け |
| **Quality** | 4 vCPU+ / 8 GiB+ | `quality` | `2048m` | `4.0` | `4`（cgroup 上限まで） | `1` | `0`（常駐） | `beam_search`（`beam_width=4`）と ONNX メモリアリーナ有効化。高精度重視環境向け |

共通の上限値として `AIAGENT_ASR_PIDS_LIMIT`（既定 `128`）が適用されます。

## 5. オフライン / エアギャップ環境向けモデル事前配置

外部ネットワークへのアクセスが遮断された環境では、あらかじめ検証済みのモデルファイル（`kanaria-v1.0-int8` および `silero-vad-v6.3`）を `asr_model_cache` ボリュームに配置し、`AIAGENT_ASR_OFFLINE_MODE=1` で起動します。

### 手順例

1. インターネット接続可能な作業端末でモデルキャッシュディレクトリへダウンロードし、SHA-256 検証済みのディレクトリを取得します。
2. エアギャップ対象ホストの Docker ボリューム `aiagent-asr-model-cache`（または `AIAGENT_ASR_MODEL_VOLUME` で指定した名前）を作成し、ファイルを展開します。
3. コンテナ内実行ユーザー `10001:10001` が読み取れるよう所有権を設定します。

```sh
# ボリューム作成
docker volume create aiagent-asr-model-cache

# 事前に準備した tar.gz をボリュームへ展開し、UID/GID 10001:10001 に設定
docker run --rm \
  -v aiagent-asr-model-cache:/var/lib/aiagent/asr-models \
  -v "$(pwd)/kanaria-models.tar.gz:/seed/kanaria-models.tar.gz:ro" \
  alpine:3.20 sh -c '
    tar -xzf /seed/kanaria-models.tar.gz -C /var/lib/aiagent/asr-models &&
    chown -R 10001:10001 /var/lib/aiagent/asr-models &&
    chmod -R u=rwX,g=rX,o= /var/lib/aiagent/asr-models
  '
```

4. `AIAGENT_ASR_OFFLINE_MODE=1` を設定して Compose オーバーレイを起動します。起動後は `/readyz` が `{"status":"ready","asr_enabled":true,"model_loaded":false,"model_installed":true}` を返し、外部への HTTP 通信を一切行わずに推論を実行できます。

## 6. 運用チェックコマンド

```sh
# 生存確認（コンテナ内部または rpc ネットワークから）
curl -sf http://asr-worker:9110/healthz

# 準備状態確認（モデル未ダウンロードでも HTTP 200）
curl -sf http://asr-worker:9110/readyz

# PII を含まない運用メトリクス取得
curl -sf http://asr-worker:9110/metrics
```
