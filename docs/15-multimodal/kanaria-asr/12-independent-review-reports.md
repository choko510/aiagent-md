# Kanaria Native ASR 独立レビュー監査証跡（Round 1 & Round 2）

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Round 1 監査対象 SHA**: `1a1b1b7`
- **Final Code HEAD（Round 2 検証済み）**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **作成日**: `2026-12-11`

## 1. 独立レビュー体制と最終判定

実装完了後、専門領域の異なる 3 名の独立レビュアー（A / B / C）による 2 ラウンド監査を実施しました。

| レビュアー | 担当領域 | Round 1 指摘件数（`1a1b1b7`） | Round 2 再監査結果（`23182131`） |
| --- | --- | --- | --- |
| **Reviewer A** | 推論エンジン・音声前処理・VAD 正確性 | P0: 0 / P1: 4 / P2: 4 / P3: 2 | **`PASS_0_P0_P1_P2`**（残存 0） |
| **Reviewer B** | パフォーマンス・リソース管理・スケジューラ・Docker | P0: 1 / P1: 5 / P2: 4 / P3: 2 | **`PASS_0_P0_P1_P2`**（残存 0） |
| **Reviewer C** | プロダクト統合・API 設計・セキュリティ | P0: 2 / P1: 4 / P2: 4 / P3: 2 | **`PASS_0_P0_P1_P2`**（残存 0） |
| **合計** | **全領域** | **P0: 3 / P1: 13 / P2: 12 / P3: 6（計 34 件）** | **P0: 0 / P1: 0 / P2: 0 / リグレッション 0** |

## 2. Round 1 指摘事項と是正内容（`1a1b1b7` → `23182131`）

### 2.1 Reviewer A（推論・音声処理・VAD）

- **推論・特徴量抽出（`kanaria.py`）**
  - NaN / Inf 入力や極短音声（len=1 等）に対する前処理ガード、トークンデコード境界条件、およびモデル出力契約（未サポートの単語単位タイムスタンプ・信頼度を捏造しない）の厳格化を実施。
- **VAD セグメンタ（`vad.py`）**
  - 非有限値（NaN / Inf）入力を `AsrErrorCode.INVALID_AUDIO` で即時拒否。
  - 512 サンプル以外の任意長チャンクが供給された場合でもサンプル欠落なく内部バッファリングして 512 サンプル単位へフレーミングするよう改善。
  - 小さな `max_utterance_ms` 設定時に強制分割オーバーラップが無限スラッシングを起こさない境界ロジックへ修正。
- **音声前処理（`preprocessor.py`）**
  - FFmpeg サブプロセス起動時の `-nostdin` 指定、`selectors` による非ブロッキング読み取りと有界 stderr ドレイン、およびキャンセル・タイムアウト時のプロセスグループ確実回収を強化。

### 2.2 Reviewer B（パフォーマンス・リソース管理・スケジューラ・Docker）

- **スケジューラ（`scheduler.py`）**
  - 待機キュー内ジョブのキャンセル時にワーカー完了を待たず即時起床して `AsrErrorCode.CANCELLED` を返すよう修正。
  - タイムアウト発生時に `jobs_timed_out` と `jobs_cancelled` が二重計上される不具合を修正（タイムアウト時は `jobs_timed_out` のみ加算）。
  - シャットダウン・アイドルアンロードの競合状態を解消し、非同期終了処理を整備。
- **設定・プリセット（`config.py`）**
  - `effective_cpu_count()` による cgroup v1/v2 上限検出と `encoder_threads <= max(1, avail_cpu // max_concurrency)` の自動クランプを徹底。
  - `AIAGENT_ASR_MODEL_DIR` 等のエイリアス整合性とバリデーション範囲を厳密化。
- **ワーカー・Docker（`worker.py`, `Dockerfile.asr`, `compose.asr.yaml`）**
  - シグナルハンドラ内で別スレッドから `request_server_shutdown()` を呼び、メインスレッド側で同期的に `scheduler.shutdown()` を完了する安全な終了シーケンスへ修正。
  - `compose.asr.yaml` の既定メモリ上限を安全下限の `768m` とし、`MALLOC_ARENA_MAX=2`・`OMP_NUM_THREADS=1`・`OPENBLAS_NUM_THREADS=1`・`/readyz` ヘルスチェックを統一。

### 2.3 Reviewer C（プロダクト統合・セキュリティ）

- **[C-P0-1] WebSocket 事前認証 & CSWSH 防御（`asr_routes.py`）**
  - `POST /v1/asr/realtime/ticket`（60 秒 TTL・単回使用・SHA-256 ハッシュ保持）を追加し、`WS /v1/asr/realtime` で `accept()` 前にチケット検証・クエリパラメータ（`tenant_id`/`user_id`/`ticket`）拒否・同一オリジン検証・`262,144` B フレーム上限（Close `1009`）を実装。
- **[C-P0-2 / C-P3-1] オペレータ RBAC の Fail-Closed 化（`asr_routes.py`）**
  - `PATCH /v1/asr/config`, `POST /v1/asr/models/{model_id}/download`, `DELETE /v1/asr/models/{model_id}`, `GET /v1/asr/metrics` に `_operator_scope`（非オペレータは `403 OPERATOR_REQUIRED`、`AIAGENT_ASR_OPERATOR_TOKEN` の定数時間比較対応）を導入。
- **[C-P1-1] 同一テナント内ユーザー間の重複排除キャッシュ分離（`service.py`）**
  - `_DedupKey` に `eff_user` および `provider.capabilities.model_version` を追加。
- **[C-P1-2] モデル取得ポート制限 & DNS リバインディング TOCTOU 対策（`model_manager.py`）**
  - `443` 以外のポートを `SSRF_BLOCKED` で拒否し、`_PinnedHTTPSConnection` / `_PinnedHTTPSHandler` で検証済み IP へ直接接続（TLS SNI + `Host` 維持）。
- **[C-P1-3] `audio_bytes` 拡張子許可リスト & 尺上限強制（`service.py`）**
  - `SUPPORTED_MEDIA_EXTENSIONS` 検証とパストラバーサル拒否、`max_audio_duration_seconds` 超過時の `AUDIO_TOO_LONG` 送出を追加。
- **[C-P1-4] アトミック設定更新 & リアルタイム無効化伝播（`asr_routes.py`）**
  - `copy.deepcopy(self._config)` + `validate()` によるロールバック保証と `realtime_manager._enabled` への即時伝播を実装。
- **[C-P2-1] イベントループ非ブロッキング化 & ストリーム尺上限（`service.py`）**
  - `stream_pcm_16k_mono()` の読取を `asyncio.to_thread` へオフロードし、チャンクループ内でも `segmenter.sample_offset` による尺上限を強制。
- **[C-P2-2] `agent_bridge.py` の `max_chars` 厳密適用**
  - `formatted_segments` 追加前に文字数予算を判定し、`segments`・`summaryText` 双方で `max_chars` 超過を防止。
- **[C-P2-3] セッション単位 VAD バックエンド生成（`asr_routes.py`）**
  - `AsrRuntimeContainer` に `vad_backend_factory` を追加し、同時セッション間での VAD 状態共有を回避。
- **[C-P2-4] 回帰テスト拡充（`test_kanaria_asr.py`）**
  - 上記全セキュリティ・信頼性項目の自動回帰テスト（`TestReviewCSecurityAndReliabilityRegressions`）を追加。

## 3. Round 2 再監査結果（最終コード HEAD `231821316df7fc23571a1a32e9893a7d068217d3`）

- Reviewer A / B / C 全員が修正差分および回帰テスト結果を再検証し、**P0 = 0 / P1 = 0 / P2 = 0** を確認。
- 既存の `test_kanaria_asr.py` およびマルチモーダル既存テストへのリグレッションなし。
- 最終判定: **3/3 レビュアー `PASS_0_P0_P1_P2`**。
