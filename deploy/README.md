# aiagent-md Deployment & Operator Guide (W4-AI-01)

## 1. 信頼境界とプロファイルの区別

- **Development (`AIAGENT_PROFILE=development`)**: 単一ホスト Docker Compose (`deploy/compose/compose.yaml` + `deploy/compose/compose.dev.yaml`)。`cell` コンテナは同一ホストカーネル上で動作するため、**本番の 2VM KVM 隔離と同等ではない**。Operator CLI / `status` / `plan` は常に開発環境であることを明示し、本番とは表示しない。
- **Production (`AIAGENT_PROFILE=production`)**: Ubuntu Server 上で KVM/QEMU の 2VM 構成（Trusted Control VM + Untrusted Execution VM、NIC なし・vsock のみ）を前提とする。以下のいずれかが欠落している場合は **fail-closed で起動を拒否**する:
  1. `/etc/aiagent/isolation.json`（`deploy/kvm/verify-topology.sh` が生成する 4 項目の attestation）
  2. 必須の `_FILE` マウント秘密ファイル（`deploy/scripts/gen-secrets.sh` で root:10001・0440 生成、非空）
  3. `deploy/compose/egress.json`（許可宛先設定）
  4. 少なくとも 1 つの実モデルプロバイダキー（`FakeModel` のみの構成は本番拒否）

---

## 2. Operator CLI (`aiagent-ops`) 実行手順

Linux (Ubuntu Server) 上の標準エントリポイント:
- `./deploy/scripts/aiagent-ops <subcommand>` （または `python -m aiagent_core.ops <subcommand>`）
- 秘密（DSN / トークン / API キー）は CLI 引数に渡さない。`--dsn-file <path>` または `AIAGENT_MIGRATE_DSN_FILE` を使用する。

### A. 開発環境（単一ホスト Docker Compose）

```bash
# 1. 前提検査（変更なし）
./deploy/scripts/aiagent-ops --profile development doctor

# 2. 実行計画確認（read-only）
./deploy/scripts/aiagent-ops --profile development plan

# 3. 初回インストール（秘密生成・Web UI ビルド・イメージビルド・DB 初期化・初回 admin 作成）
#    再実行しても既存の秘密・テナント・オーナーは上書きされない（冪等）。
sudo sh deploy/scripts/gen-secrets.sh
./deploy/scripts/aiagent-ops --profile development install --yes --build-web --build-images

# 4. 起動（graceful drain 付き停止は stop）
./deploy/scripts/aiagent-ops --profile development start --project aiagentdev
./deploy/scripts/aiagent-ops --profile development status
./deploy/scripts/aiagent-ops --profile development stop --project aiagentdev --drain-seconds 30
```

> Note: `docker compose -p aiagentdev -f deploy/compose/compose.yaml -f deploy/compose/compose.dev.yaml up -d --wait` を直接使う場合でも、`client/dist/rust-web` がビルド済みなら `api` が `http://127.0.0.1:8080/` で Rust/WASM Web UI をデフォルト配信する（React UI は廃止済み）。永続ボリューム (`pgdata`, `aiagent-memory-tombstones`) を残すため `down -v` は使わない。

### B. 本番環境（Ubuntu Server 2VM KVM — 実機ゲートあり）

実 KVM ホスト（`/dev/kvm` + `qemu-kvm` + `libvirt-daemon-system` + `cloud-image-utils`）でのみ実行する。

```bash
# 1. 事前診断（/dev/kvm 欠落時は exit 2 で安全停止）
./deploy/scripts/aiagent-ops --profile production doctor

# 2. Operator Host 上で 2VM 作成（既存 VM/ディスクと同名衝突時は exit 3 で上書き拒否）
sudo BASE_SHA256=<ubuntu-cloudimg-sha256> bash deploy/kvm/provision.sh

# 3. Trusted Control VM 内で秘密生成・イメージビルド・境界検証（attestation 発行）
sudo sh deploy/scripts/gen-secrets.sh
# （deploy/compose/secrets/anthropic_api_key 等へ実プロバイダ鍵を配置、deploy/compose/egress.json を作成）
sh deploy/docker/build.sh
sudo bash deploy/kvm/verify-topology.sh   # -> /etc/aiagent/isolation.json

# 4. 起動前検査・起動
./deploy/scripts/aiagent-ops --profile production start --project aiagent
./deploy/scripts/aiagent-ops --profile production status
```

実 KVM が存在しない開発環境では `provision.sh` / `verify-topology.sh` を実行せず、`python3 deploy/kvm/acceptance.py capabilities` が `BLOCKED_HOST_UNAVAILABLE` を返す。実機ゲート手順は [deploy/kvm/ACCEPTANCE.md](kvm/ACCEPTANCE.md) を参照。

### C. Upgrade / Backup / Quarantined Restore

```bash
# スキーマアップグレード（forward-only; 本番 down 禁止）
./deploy/scripts/aiagent-ops --dsn-file deploy/compose/secrets/migrate_dsn upgrade --dry-run
./deploy/scripts/aiagent-ops --dsn-file deploy/compose/secrets/migrate_dsn upgrade --mode offline

# バックアップ（DB + 暗号化 Artifact + 非秘密 key 参照 + SHA-256 manifest; 平文秘密を含めない）
./deploy/scripts/aiagent-ops --dsn-file deploy/compose/secrets/migrate_dsn backup \
  --out-dir /var/backups/aiagent/$(date -u +%Y%m%dT%H%M%SZ) \
  --artifact-dir memory_tombstones=/var/lib/aiagent/memory-tombstones

# 初回のみ: 外部 Erasure Tombstone Ledger（generation 0 + 封印 `.head`）初期化
./deploy/scripts/aiagent-ops erasure-tombstone-init \
  --tombstone-log-path /var/lib/aiagent/memory-tombstones/erasure.jsonl \
  --tombstone-hmac-key-file deploy/compose/secrets/memory_tombstone_hmac_key

# 隔離ターゲットへのリストア（復元後に自動 quarantine + 外部 Erasure Tombstone 検証・再適用）
./deploy/scripts/aiagent-ops restore \
  --backup-dir /var/backups/aiagent/<snapshot> \
  --target-dsn-file /run/secrets/quarantine_migrate_dsn \
  --tombstone-log-path /var/lib/aiagent/memory-tombstones/erasure.jsonl \
  --tombstone-hmac-key-file deploy/compose/secrets/memory_tombstone_hmac_key \
  --ack-isolated-target

# 隔離検査（read-only）→ UNKNOWN 副作用照合 → Memory/Erasure 照合（Legal Hold 競合解消後）→ 明示的な採用
AIAGENT_HV_RESTORE_DSN="postgresql://..." python3 deploy/kvm/restore_probe.py --inspect
python -m aiagent_core.admin memory-reconcile
./deploy/scripts/aiagent-ops --dsn-file /run/secrets/quarantine_migrate_dsn erasure-reconcile \
  --tombstone-log-path /var/lib/aiagent/memory-tombstones/erasure.jsonl \
  --tombstone-hmac-key-file deploy/compose/secrets/memory_tombstone_hmac_key
./deploy/scripts/aiagent-ops --dsn-file /run/secrets/quarantine_migrate_dsn adopt-runs
```

---

## 3. AI-02 / AI-03 向けインターフェース契約

### プロファイル・基本環境変数
- `AIAGENT_PROFILE`: `"production"` | `"development"` | `"test"`（未指定既定は `"production"`）
- `AIAGENT_ISOLATION_ATTESTATION_FILE`: 本番既定 `/etc/aiagent/isolation.json`（Compose 内 `/run/aiagent/isolation.json` へ `:ro` マウント）
- `AIAGENT_DRAIN_S`: グレースフル停止期限秒（Compose `stop_grace_period: 30s` 整合、gateway 既定 `20` / runtime 既定 `25`）

### Health / Readiness エンドポイント契約 (`aiagent_core.service.Lifecycle`)
- Compose 全常駐サービス（`api`: `8080`、他サービス: `AIAGENT_HEALTH_HOST=0.0.0.0`, `AIAGENT_HEALTH_PORT=9100`）は以下を公開:
  - `GET /healthz` -> `200 {"status": "alive", "service": "<name>"}`
  - `GET /readyz` -> `200 {"ready": true, "checks": {...}}` または `503 {"ready": false, "checks": {...}}`
- **AI-02（Resource Governance）接続点**:
  - 各サービスは `life.checks["resources"] = <async check>` を登録することで、`aiagent-ops status` の `dependencies.resources.runtimeCheck` と Compose `/readyz` ヘルスチェックへ透過的に接続される（秘密情報を含めないこと）。
- **AI-03（Model Provider）接続点**:
  - `model-gateway` は `life.checks["providers"] = <async check>` を登録することで、`aiagent-ops status` の `dependencies.providers.gatewayCheck` へ透過的に接続される。
  - 秘密ファイル配置先（`deploy/scripts/gen-secrets.sh` で `0440 root:10001` 生成、Compose では `/run/secrets/<name>` へマウント）:
    - `anthropic_api_key` -> `AIAGENT_ANTHROPIC_API_KEY_FILE`
    - `openai_api_key` -> `AIAGENT_OPENAI_API_KEY_FILE`
    - `gemini_api_key` -> `AIAGENT_GEMINI_API_KEY_FILE`
    - `openai_compat_api_key` -> `AIAGENT_OPENAI_COMPAT_API_KEY_FILE`
  - Egress Proxy 契約: `AIAGENT_EGRESS_PROXY_MODEL=http://sentinel:3128` + `AIAGENT_EGRESS_MODEL_TOKEN_FILE=/run/secrets/egress_model_token`（本番では必須、空ファイル指定時は `config.secret()` が fail-closed で `ConfigError` を送出するため未設定時は env を空文字列 `""` とする）。

### 機能フラグ・Hard-off 契約 (W4-C10 / DEP-07)
- 無効時は SDK import や外部通信を行わない。本番 (`AIAGENT_PROFILE=production`) では以下を hard-off 維持:
  - `AIAGENT_MEMORY_SEMANTIC_ENABLED=0`
  - `AIAGENT_MEMORY_AUTOSAVE_ENABLED=0`
  - `AIAGENT_WATCH_AUTO_DISPATCH_ENABLED=0`
  - `AIAGENT_EVENT_INGESTION_ENABLED=0` / `AIAGENT_EVENT_INGESTION_AUTO_WORKER=0`
  - `AIAGENT_DEVICE_ENABLED=0`
