# Kanaria Native ASR 外部ゲート一覧（R11 クローズ済み項目 & 残存外部ゲート）

- **対象 PR**: `#175`（Draft）
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **origin/main 統合コミット（PR `#172` `fbe044d5` マージ後）**: `6543ca616085341728547f4cae7e5ae559479335`
- **更新日**: `2026-12-11`

本ドキュメントでは、Wave 10 時点で定義した外部ゲートのうち **R11 でクローズ（または CI 自動実行へ移行）した項目** と、**本番昇格前に残存する外部ハードウェア・大規模評価ゲート** を明確に区分します。

## 1. R11 でクローズ / CI 自動実行へ移行した検証ゲート

| 項目 | R11 以前の状態 | R11 での到達状態 | ステータス |
| --- | --- | --- | --- |
| **マルチプロセス Worker RPC E2E & フェイルオーバー** | 単一プロセス内モック中心 | `API_PID != WORKER_PID` での HMAC-SHA256 認証付き独立 Python ASR ワーカー RPC E2E、未認証拒否、停止時 `503 WORKER_UNAVAILABLE`（無断フォールバック禁止）、再起動復旧を自動検証 | **CLOSED（ローカル検証済み）** |
| **100 回連続 VAD + ASR ライフサイクル・ソーク** | 長時間セッション参照カウント未自動検証 | 同一 `SharedSileroVadModel` で 100 回連続実行し、`+0.00 MiB` ドリフト、`active_sessions == 0`、`refcount == 0` を確認 | **CLOSED（ローカル検証済み）** |
| **実 Docker コンテナ プロダクト E2E（旧 Gate 3）** | サンドボックス Docker 不在により完全未実行 | GitHub Actions CI ジョブ `docker-asr-product-e2e`（`Docker ASR Product E2E (Worker RPC + Real Kanaria INT8)`）として自動実行化。実コンテナでのビルド、隔離 ASR ワーカー起動、RPC 経由の実 Kanaria INT8 文字起こしを検証 | **CLOSED / PASS**（Run `48727760611` Job `149789489168` @ `a1d310d2`, `4m40s`, cgroup peak `459.0 MiB / 768 MiB`） |

## 2. 残存する外部ゲート（マージ前必須 CI & 本番昇格前ハードウェア/評価ゲート）

| Gate ID | ゲート名 | 必須理由（環境・規模制約） | 合格基準 | 現在ステータス |
| --- | --- | --- | --- | --- |
| **Gate A（旧 Gate 5）** | **PR `#175` 必須 GitHub Actions CI（`docker-asr-product-e2e` 含む）& メンテナ承認** | `main` マージ前に全必須 CI チェックおよび実 Docker E2E のライブ通過とメンテナ Approve が必須 | コミット `a1d310d2335bfcd850233a7910a78d67df616dc3` 上の全必須 CI **22/22 PASS**（`docker-asr-product-e2e` 含む）達成済み。メンテナ Approve 取得で完了 | **CI PASS（22/22）・メンテナ Approve 待ち** |
| **Gate B（旧 Gate 1）** | **ARM64（`aarch64`）実機ハードウェアベンチマーク** | サンドボックスおよび標準 CI ランナーは `x86_64` のみで、ARM64 実機の推論速度・メモリ特性は未計測 | ARM64 実機（Apple Silicon Linux VM / AWS Graviton / Raspberry Pi 5 等）で `kanaria-v1.0-int8` + `silero-vad-v6.3` の RTF・ピーク RSS・出力整合性を記録 | **OPEN（本番昇格前）** |
| **Gate C（旧 Gate 4）** | **正式な複数話者日本語 WER / CER コーパス評価** | 公開大規模コーパス群（JSUT / CommonVoice ja / ReazonSpeech / TEDxJP 等）での統計的精度評価は外部環境で実施が必要 | `asr-ja-bench` / `jacer` を用いて ITN（数値表記正規化）あり・なし双方の WER / CER ベースラインを記録 | **OPEN（本番昇格前）** |
| **Gate D（旧 Gate 2）** | **本番規模ロードテスト & 低スペック実機 cgroup ティア別ソーク** | サンドボックスおよび短期 CI ランナーでは本番トラフィック規模の長期物理 cgroup ソークを実施不可 | 1 vCPU / 2 GiB（`mem_limit: 768m`）・2 vCPU / 4 GiB・4 vCPU / 8 GiB の各ティアで OOMKill ゼロ・メモリ安定・共存 HTTP p95 非劣化を確認 | **OPEN（本番昇格前）** |

## 3. 運用上の取り扱い

- コード品質・セキュリティ・マルチモーダル統合・マルチプロセス RPC 配線・独立レビュー（Wave 9 および R11 Stage F Round 2）において、**未解決の P0 / P1 / P2 ブロッカーは 0 件**です。
- **Gate A**（CI 22/22 PASS 済み・残るはメンテナ Approve のみ）を Draft 解除および `main` マージの必須条件とし、**Gate B〜D** を本番プロモーション・リリースノート公開前の必須条件として運用します。
