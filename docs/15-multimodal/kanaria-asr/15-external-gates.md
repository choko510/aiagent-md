# Kanaria Native ASR 外部ゲート一覧（本番昇格・マージ前要件）

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **作成日**: `2026-12-11`

本ドキュメントは、サンドボックス環境の物理的制約によりローカル検証だけでは完結できない **5 つの外部ゲート（External Gates）** を定義します。本番昇格および `main` へのマージ前に、各ゲートの完了を確認してください。

## 外部ゲート一覧

| Gate ID | ゲート名 | 必須理由（サンドボックス制約） | 合格基準 |
| --- | --- | --- | --- |
| **Gate 1** | **ARM64 (`aarch64`) 実機ランタイム & ベンチマーク検証** | サンドボックス環境は `x86_64` のみ。CI のマルチアーキテクチャクロスビルドでイメージ生成は検証可能だが、実機 ARM64 CPU 上での推論速度・メモリ特性は未計測 | ARM64 実機（Apple Silicon Linux VM / AWS Graviton / Raspberry Pi 5 等）で `kanaria-v1.0-int8` + `silero-vad-v6.3` を実行し、RTF・ピーク RSS・出力整合性が許容基準内であることを記録 |
| **Gate 2** | **低スペック実機ティア別ソーク試験** | サンドボックスでは実コンテナ cgroup 制約下の長時間物理ソークを実施不可 | 以下の 3 ティアで実 Docker コンテナの cgroup 制限付きソーク試験を実施し、OOMKill ゼロ・メモリドリフト安定・共存 HTTP p95 劣化なしを確認：<br>• **1 vCPU / 2 GiB**（`low_resource`, `mem_limit: 768m`）<br>• **2 vCPU / 4 GiB**（`low_resource` / `balanced`）<br>• **4 vCPU / 8 GiB**（`balanced` / `quality`） |
| **Gate 3** | **実機 Docker ビルド & Compose 起動スモーク** | サンドボックス VM 内に Docker デーモンが存在しないため、実ビルド・実コンテナ起動は外部ホストまたは CI ランナーで実行が必要 | 1. `sh deploy/docker/build.sh --with-asr --verify-entrypoints` が成功し、既存 7 イメージのサイズ増加が 0 B であること<br>2. `docker compose -f deploy/compose/compose.yaml -f deploy/compose/compose.asr.yaml up -d` で `asr-worker` が `healthy` になり、`/healthz`・`/readyz`・`/metrics` が正常応答すること<br>3. エアギャップ事前配置ボリューム + `AIAGENT_ASR_OFFLINE_MODE=1` で外部通信ゼロのまま推論できること |
| **Gate 4** | **大規模日本語コーパス精度評価（`asr-ja-bench` / `jacer`）** | サンドボックスでは公開ベンチマークコーパス群の一括ダウンロードおよび長時間推論を実行していない | JSUT、CommonVoice（ja）、ReazonSpeech、TEDxJP 等の代表的日本語コーパスで `asr-ja-bench` / `jacer` を実行し、数値表記正規化あり・なし双方の CER ベースラインを記録 |
| **Gate 5** | **PR `#175` 必須 GitHub Actions CI & メンテナレビュー承認** | 自動検証に加え、リポジトリ規定の必須 CI チェック全通過および人間メンテナによる最終承認が必要 | PR `#175` の全必須 GitHub Actions チェックが緑（PASS）となり、メンテナの Approve 取得後に Draft 解除・`main` マージを実施 |

## 運用上の取り扱い

- 上記 5 ゲートはすべて **明確に特定・分離された外部検証項目** であり、コード品質・セキュリティ・単体/結合テスト・独立レビュー（Wave 9）に未解決のブロッカー（P0/P1/P2）は残存していません。
- Gate 5（CI 全通過 & メンテナ承認）は `main` マージの必須条件、Gate 1〜4 は本番プロモーションおよびリリースノート公開前の必須条件として運用します。
