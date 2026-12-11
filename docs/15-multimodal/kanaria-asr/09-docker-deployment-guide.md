# Kanaria Native ASR Docker & セルフホスティング導入ガイド

- **対象 PR**: `#175`
- **Base SHA (`origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **更新日**: `2026-12-11`

## 1. 概要と既存イメージへの影響

Kanaria Native ASR は、既存の 7 つのデフォルト Docker イメージ（`api` / `runtime` / `gateways` / `sentinel` / `migrate` / `cell` / `all`）から完全に分離された **オプトイン専用の isolated ASR worker service イメージ**（`aiagent/asr`）として提供されます。

- **既存 7 イメージへのサイズ影響**: **0 B**（標準 `api` イメージには `numpy` / `onnxruntime` を一切追加せず、`deploy/docker/build.sh` に `--with-asr` を指定した場合のみ `aiagent/asr` をビルド）
- **ランタイム構成**: `aiagent-core`（HMAC-SHA256 RPC サーバ）+ `aiagent-multimodal[asr]`（CPU 専用 ONNX Runtime + NumPy）+ 最小構成の `ffmpeg`（CUDA / GPU ランタイム・PyTorch・Playwright・モデル重みファイルはイメージ内に一切同梱しない）
- **マルチアーキテクチャ対応**: `linux/amd64` および `linux/arm64`（ベースイメージ: `python:3.13-slim@sha256:e48f59cdba69a3cbd9ed2cf0f348d90d45a8d350d98134cf1070bc106ee9ed90`）

## 2. コンテナ仕様（`Dockerfile.asr` / `compose.asr.yaml`）

| 項目 | 設定値 | 根拠ファイル |
| --- | --- | --- |
| イメージ名 | `${AIAGENT_IMAGE_PREFIX:-aiagent}/asr:${TAG:-dev}` | `deploy/compose/compose.asr.yaml` |
| 依存パッケージエクスポート | `uv export --locked --no-dev --no-hashes --no-editable --package aiagent-core --package aiagent-multimodal --extra asr` | `deploy/docker/Dockerfile.asr` |
| エントリポイント | `python -m aiagent_multimodal.asr.worker` | `deploy/docker/Dockerfile.asr` |
| 内部 RPC 待受 | `AIAGENT_ASR_WORKER_RPC_BIND=tcp:0.0.0.0:9110`（`EXPOSE 9110`、ホスト公開禁止・`rpc` 内部ネットワーク専用） | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| ローカルヘルスプローブ | `AIAGENT_ASR_WORKER_HEALTH_HOST=127.0.0.1`, `AIAGENT_ASR_WORKER_HEALTH_PORT=9111`（`/healthz`, `/readyz`, `/metrics`） | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| API オーバーレイ設定 (`services.api`) | `AIAGENT_ASR_EXECUTION_MODE=worker`, `AIAGENT_ASR_WORKER_ENDPOINT=tcp:asr-worker:9110`, `AIAGENT_API_ASR_RPC_KEY_FILE=/run/secrets/api_asr_rpc_key`, `AIAGENT_ASR_MAX_INPUT_BYTES`, `AIAGENT_ASR_MAX_SPOOL_BYTES`, `AIAGENT_ASR_TIMEOUT_SECONDS` | `deploy/compose/compose.asr.yaml` |
| RPC 認証シークレット | Docker Secrets (`api_asr_rpc_key` → `/run/secrets/api_asr_rpc_key`, `asr_worker_rpc_keys` → `/run/secrets/asr_worker_rpc_keys`) | `deploy/compose/compose.asr.yaml` |
| 実行ユーザー | 非 root `10001:10001`（`aiagent`, `/usr/sbin/nologin`） | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| ハードニング & tmpfs | `read_only: true`, `cap_drop: [ALL]`, `security_opt: ["no-new-privileges:true"]`, `tmpfs: ["/tmp:size=64m,mode=1777", "/var/lib/aiagent/asr-spool:size=${AIAGENT_ASR_SPOOL_TMPFS_SIZE:-128m},mode=0750,uid=10001,gid=10001"]` | `deploy/compose/compose.asr.yaml` |
| アップロード / スプール整合容量 | 最大入力 `64 MiB` (`67108864`) / スプール上限 `96 MiB` (`100663296`) / スプール `tmpfs` `128 MiB`（API と Worker で同一上限を共有） | `deploy/compose/compose.asr.yaml` |
| グレースフル停止 | `stop_grace_period: 30s`（`SIGTERM` / `SIGINT` で 9 ステップ安全終了） | `deploy/compose/compose.asr.yaml` / `worker.py` |
| モデル永続化ボリューム & 設定状態 | `asr_model_cache:/var/lib/aiagent/asr-models`（永続オーバーライド `AIAGENT_ASR_CONFIG_STATE_PATH=/var/lib/aiagent/asr-models/runtime-config.json`） | `deploy/compose/compose.asr.yaml` |
| メモリアリーナ・スレッド制御 | `MALLOC_ARENA_MAX=2`, `OMP_NUM_THREADS=1`, `OPENBLAS_NUM_THREADS=1` | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |
| ヘルスチェック | 15 秒間隔 / timeout 5 秒 / retries 6 / start_period 20 秒。`GET http://127.0.0.1:${AIAGENT_ASR_WORKER_HEALTH_PORT:-9111}/healthz` が HTTP 200 かつ `status`/`state` が `ok` / `ready` / `model_not_downloaded` / `disabled` であれば正常判定 | `deploy/docker/Dockerfile.asr` / `compose.asr.yaml` |

> **設計上のポイント**: ヘルスプローブ (`127.0.0.1:9111/healthz`) を RPC ポート (`9110`) から分離し、`model_not_downloaded` や `disabled` でも HTTP 200 を返す設計により、初回起動時にモデル未取得のままでもコンテナが再起動ループに陥りません。

## 3. ビルド・シークレット準備・起動手順

### 3.1 オプトインビルド（`deploy/docker/build.sh`）

```sh
# 既存 7 イメージ + dedicated Python ASR worker をビルドし、エントリポイント検証を実行
sh deploy/docker/build.sh --with-asr --verify-entrypoints

# マルチアーキテクチャビルド例
sh deploy/docker/build.sh --with-asr --platform linux/amd64,linux/arm64
```

`--verify-entrypoints` では `asr` イメージに対して以下が自動検証されます:
- `aiagent_multimodal.asr.worker` が import 可能であること
- `ffmpeg` が `PATH` 上に存在すること
- `torch` および `playwright` がインストールされていないこと

### 3.2 HMAC-SHA256 RPC シークレット作成と Docker Compose オーバーレイ起動

```sh
# 32 バイト以上の hex 共有鍵を生成（secrets/ ディレクトリ）
mkdir -p deploy/compose/secrets
RPC_KEY=$(openssl rand -hex 32)
printf '%s\n' "$RPC_KEY" > deploy/compose/secrets/api_asr_rpc_key
printf 'api:%s\n' "$RPC_KEY" > deploy/compose/secrets/asr_worker_rpc_keys
chmod 600 deploy/compose/secrets/api_asr_rpc_key deploy/compose/secrets/asr_worker_rpc_keys

# 基本スタックに api + asr-worker オーバーレイを追加して起動
docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.asr.yaml up -d
```

## 4. CI 検証（`docker-asr-product-e2e`）

GitHub Actions ワークフローに `docker-asr-product-e2e` ジョブを組み込み、以下を継続検証します:
- `aiagent/asr` イメージの実ビルドと `--verify-entrypoints` 検証
- `compose.yaml` + `compose.asr.yaml` オーバーレイ構成での `api` → 内部 `rpc` ネットワーク → `asr-worker` の HMAC-SHA256 認証付き疎通およびヘルスプローブ検証

## 5. 推奨リソースプロファイル

CFS スロットリングを防ぐため、`AIAGENT_ASR_ENCODER_THREADS * AIAGENT_ASR_MAX_CONCURRENCY <= AIAGENT_ASR_CPU_LIMIT` を必ず維持します（`AsrConfig.from_env()` でも自動クランプ）。

| プロファイル | 対象ホスト | `AIAGENT_ASR_PRESET` | `AIAGENT_ASR_MEM_LIMIT` | `AIAGENT_ASR_CPU_LIMIT` | `ENCODER_THREADS` | `MAX_CONCURRENCY` | `IDLE_UNLOAD_SECONDS` | 備考 |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| **Minimum** | 1 vCPU / 2 GiB | `low_resource` | `768m` | `1.0` | `1` | `1` | `60` | ピーク INT8 RSS ~550–650 MiB のため `768m` が安全下限 |
| **Low（既定）** | 2 vCPU / 4 GiB | `low_resource` | `768m` | `1.0` | `1` | `1` | `120` | `compose.asr.yaml` 既定設定 |
| **Balanced（スループット重視）** | 2–4 vCPU / 4–8 GiB | `balanced` | `1536m` | `2.0` | `1` | `2` | `300` | `1 x 2 <= 2.0` |
| **Balanced（単発低遅延重視）** | 2–4 vCPU / 4–8 GiB | `balanced` | `1536m` | `2.0` | `2` | `1` | `300` | `2 x 1 <= 2.0` |
| **Quality** | 4 vCPU+ / 8 GiB+ | `quality` | `2048m` | `4.0` | `4`（cgroup 上限まで） | `1` | `0`（常駐） | `beam_search` (`beam_width=4`) + メモリアリーナ有効 |

共通の上限値として `AIAGENT_ASR_PIDS_LIMIT`（既定 `128`）が適用されます。

## 6. オフライン / エアギャップ環境向けモデル事前配置

`compose.asr.yaml` では `AIAGENT_ASR_OFFLINE_MODE` の既定値が `1` です。エアギャップ環境では検証済みモデル（`kanaria-v1.0-int8` および `silero-vad-v6.3`）を `aiagent-asr-model-cache` ボリュームへ展開し、UID/GID `10001:10001` を設定して起動します。

```sh
docker volume create aiagent-asr-model-cache
docker run --rm \
  -v aiagent-asr-model-cache:/var/lib/aiagent/asr-models \
  -v "$(pwd)/kanaria-models.tar.gz:/seed/kanaria-models.tar.gz:ro" \
  alpine:3.20 sh -c '
    tar -xzf /seed/kanaria-models.tar.gz -C /var/lib/aiagent/asr-models &&
    chown -R 10001:10001 /var/lib/aiagent/asr-models &&
    chmod -R u=rwX,g=rX,o= /var/lib/aiagent/asr-models
  '
```

## 7. 運用チェックコマンド

```sh
# ワーカーコンテナ内のローカルヘルスプローブ (:9111)
docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.asr.yaml \
  exec asr-worker python -c "import urllib.request; print(urllib.request.urlopen('http://127.0.0.1:9111/readyz').read().decode())"

# API 経由のヘルス・メトリクス確認（HMAC-SHA256 RPC 疎通込み）
curl -sf http://localhost:8000/v1/asr/health
```
