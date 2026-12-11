# Kanaria Native ASR 独立レビュー監査証跡（Wave 9 & R11 Stage F Round 1 / Round 2）

- **対象 PR**: `#175`（Draft）
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **origin/main 統合コミット（PR `#172` `fbe044d5` マージ後）**: `6543ca616085341728547f4cae7e5ae559479335`
- **R11 Stage F Round 1 監査対象 SHA**: `f6b669c1ed49fc1d395dd2b67b7255a23d241be6`
- **Final Code HEAD（R11 Round 2 検証済み）**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **更新日**: `2026-12-11`

## 1. R11 外部レビュー指摘台帳（全 12 件 P1/P2 + 7-F ハードニング — 全件 CLOSED）

Wave 9 完了後に実施された R11 外部プロダクト監査で特定された **P1（7 件）・P2（5 件）および 7-F ハードニング項目** は、すべて実装・自動回帰テスト・独立再監査をもって `CLOSED` としました。

| Finding ID | 重大度 | 概要 | 主な実装・検証ファイル | 状態 |
| --- | --- | --- | --- | --- |
| **P1-01** | P1 | API → 独立 Python ASR ワーカー（dedicated Python ASR worker）間の HMAC-SHA256 認証付き RPC 配線、鍵未設定時 Fail-Closed、ワーカー停止時の `503 WORKER_UNAVAILABLE`（インプロセスへの無断フォールバック禁止）、自動復旧 | `asr/worker.py`, `asr/rpc_client.py`, `api/asr_routes.py`, `compose.asr.yaml` | **CLOSED** |
| **P1-02** | P1 | 既存マルチモーダル基盤（`contracts.py`, `detection.py`, `parser_registry.py`, `pipeline.py`）への音声・動画 9 形式（`wav/mp3/m4a/flac/ogg/webm/mp4/mkv/mov`）統合、`AudioVideoAsrParser` 新設、プロンプトインジェクション境界（`untrusted_asr_transcript`）と `agent_bridge.py` 連携 | `multimodal/contracts.py`, `detection.py`, `parsers/audio_video.py`, `parser_registry.py`, `pipeline.py`, `asr/agent_bridge.py` | **CLOSED** |
| **P1-03** | P1 | `PATCH /v1/asr/config` の世代番号（`expected_generation`）付き楽観ロック、再起動必須フィールド（`CONFIG_RESTART_REQUIRED`）分離、全サブシステム（`transcription_service` / `scheduler` / `realtime_manager` / `admission` / `model_manager`）への伝播と失敗時ロールバック、永続オーバーライド保存 | `asr/config.py`, `asr/worker.py`, `api/asr_routes.py` | **CLOSED** |
| **P1-04** | P1 | `SharedSileroVadModel` + `SileroVadSession` による共有 ONNX セッションとセッション単位状態の厳密分離、100 回連続実行でのリーク・参照カウント漏れゼロ（`active_sessions == 0`, `refcount == 0`） | `asr/vad.py`, `asr/service.py`, `asr/worker.py`, `api/asr_routes.py` | **CLOSED** |
| **P1-05** | P1 | VAD 推論・FFmpeg プローブ/ストリーム・ファイルハッシュ・一時ファイル I/O のイベントループ外オフロードおよび専用セマフォ管理による非ブロッキング化 | `asr/service.py`, `asr/realtime.py`, `asr/preprocessor.py`, `asr/admission.py` | **CLOSED** |
| **P1-06** | P1 | エンドツーエンド Admission Control（テナント/ユーザー同時ジョブ数・リアルタイムセッション数・VAD/FFmpeg 同時実行数・スプール容量・チケット発行レート制限 `429 Retry-After`・チケットストア上限）とジョブレジストリの先頭追い出し防止（実行中ジョブ保護） | `asr/admission.py`, `asr/service.py`, `asr/scheduler.py`, `api/asr_routes.py` | **CLOSED** |
| **P1-07** | P1 | 非同期ジョブ投入（`POST /v1/asr/jobs` → `202 Accepted`）、進捗照会（`GET /v1/asr/jobs/{id}`）、キャンセル（`POST /v1/asr/jobs/{id}/cancel`）、テナント/ユーザー分離（他者アクセスは `404`） | `asr/service.py`, `asr/worker.py`, `api/asr_routes.py` | **CLOSED** |
| **P2-01** | P2 | `asr_routes.py` / `rpc_client.py` のトップレベル遅延インポート徹底（純 Python インポート時に `numpy` / `onnxruntime` を読み込まない） | `api/asr_routes.py`, `asr/rpc_client.py` | **CLOSED** |
| **P2-02** | P2 | `AsrRuntimeContainer.shutdown()` およびワーカー/スケジューラ終了処理の冪等化 | `api/asr_routes.py`, `asr/service.py`, `asr/scheduler.py`, `asr/worker.py` | **CLOSED** |
| **P2-03** | P2 | 実 Docker コンテナによる API ↔ 独立 ASR ワーカー RPC + 実 Kanaria INT8 モデル E2E 検証の GitHub Actions CI 組み込み（`docker-asr-product-e2e`） | `.github/workflows/`, `deploy/compose/compose.asr.yaml`, `deploy/docker/Dockerfile.asr` | **CLOSED** |
| **P2-04** | P2 | 永続設定オーバーライドファイル（`config_state_path`）の再起動跨ぎ復元および 2 回目以降の `PATCH` における既存オーバーライド保持 | `asr/config.py`, `asr/worker.py`, `api/asr_routes.py` | **CLOSED** |
| **P2-05** | P2 | `_operator_scope` の完全 Fail-Closed 化（`None` / `0` / `""` / `False` / 例外送出すべて `403 OPERATOR_REQUIRED`、`True` のみ許可） | `api/asr_routes.py` | **CLOSED** |
| **7-F** | Hardening | `_DedupKey` への `beam_width`・VAD 閾値群・設定世代追加、HTTP エラーレスポンスのパス/内部詳細サニタイズ（`/tmp/...` 非露出）、モデルダウンロード時のポート 443 固定 & IP ピン留め | `asr/service.py`, `asr/model_manager.py`, `api/asr_routes.py` | **CLOSED** |

## 2. Stage F 独立レビュー体制と最終判定（Round 1 → Round 2）

R11 実装コミット `f6b669c1ed49fc1d395dd2b67b7255a23d241be6` に対して、専門領域の異なる 3 名の独立レビュアー（Reviewer A / B / C）による Round 1 監査を実施し、全指摘を `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82` で是正した上で Round 2 再監査を完了しました。

| レビュアー | 担当領域 | Stage F Round 1 指摘（`f6b669c1`） | Stage F Round 2 再監査（`b0d28c86`） |
| --- | --- | --- | --- |
| **Reviewer A** | マルチモーダル統合・パーサー・音声/動画ペイロード正規化・RPC クライアント | `R11-A-01`〜`R11-A-07`（7 件） | **`PASS_0_P0_P1_P2`**（P0: 0 / P1: 0 / P2: 0） |
| **Reviewer B** | VAD ライフサイクル・Admission Control・リアルタイムロック順序・FFmpeg 同時実行・設定伝播 | `B-01`〜`B-08`（8 件） | **`PASS_0_P0_P1_P2`**（P0: 0 / P1: 0 / P2: 0） |
| **Reviewer C** | ワーカー RPC セキュリティ・リアルタイム所有者検証・永続設定・ジョブキャンセル意味論・Compose | `R11-C-01`〜`R11-C-05`（5 件） | **`PASS_0_P0_P1_P2`**（P0: 0 / P1: 0 / P2: 0） |
| **合計** | **全領域** | **計 20 件（全件是正済み）** | **3/3 `PASS_0_P0_P1_P2`（残存 P0/P1/P2 = 0）** |

## 3. Stage F Round 1 全指摘事項と是正内容（`f6b669c1` → `b0d28c86`）

### 3.1 Reviewer A（`R11-A-01`〜`R11-A-07`）

| ID | 対象ファイル | 指摘内容と是正（`b0d28c86`） | 状態 |
| --- | --- | --- | --- |
| **R11-A-01** | `parsers/audio_video.py` | `_invoke_backend()` で未指定の `call_kwargs["decoding_mode"]` を直接参照し `KeyError` となる不具合を `call_kwargs.get("decoding_mode", inp.options.get("decoding_mode"))` に修正 | **CLOSED** |
| **R11-A-02** | `parsers/audio_video.py` | `_normalize_transcription_payload()` がネストされた `transcription` 付き動画ペイロードでトップレベルの `has_audio_track` / `audio_track_index` / `duration_seconds` を落とす問題を修正し、無音動画の `VIDEO_NO_AUDIO_TRACK` 警告とトラック番号保持を保証 | **CLOSED** |
| **R11-A-03** | `api/asr_routes.py` | `AsrRuntimeContainer.transcribe_bytes()` での動画結果返却・`owns_vad=True` 統一およびワーカーモード時の結果アンラップ整合性を修正 | **CLOSED** |
| **R11-A-04** | `asr/rpc_client.py` | ワーカー RPC 応答のタイムアウト・エラー変換および再接続時の状態整合性を強化 | **CLOSED** |
| **R11-A-05** | `asr/rpc_client.py` | 動画/音声ジョブ結果のフィールド正規化および欠損時フォールバック防御を整備 | **CLOSED** |
| **R11-A-06** | `api/asr_routes.py` | インプロセスモードの `POST /v1/asr/jobs/{id}/cancel` が終了済みジョブに対して `200 {"cancelled": False, "state": ...}` を返すようワーカーモードと意味論を統一 | **CLOSED** |
| **R11-A-07** | `tests/test_kanaria_asr.py` | `AudioVideoAsrParser` → `AsrRuntimeContainer.transcribe_bytes` 直結（音声・ネスト動画・無音動画）および終了済みジョブキャンセルの回帰テストを追加 | **CLOSED** |

### 3.2 Reviewer B（`B-01`〜`B-08`）

| ID | 対象ファイル | 指摘内容と是正（`b0d28c86`） | 状態 |
| --- | --- | --- | --- |
| **B-01** | `asr/service.py` | `_should_close_vad()` を導入し、`owns_vad is None` かつ `SileroVadSession` の場合は既定でクローズ対象化。さらに `submit_job` / `transcribe` / `_execute_job` / `transcribe_video` の早期エラー（`TIMEOUT`, `QUEUE_FULL`, `AUDIO_TOO_LONG`, `INVALID_AUDIO`, 無音動画早期返却）でも確実に `_close_vad_safely()` を実行 | **CLOSED** |
| **B-02** | `api/asr_routes.py` | HTTP 文字起こし/ジョブ経路で生成した `SileroVadSession` の所有権（`owns_vad=True`）と例外時解放を徹底し、完了後 `SharedSileroVadModel.active_sessions == 0` を保証 | **CLOSED** |
| **B-03** | `asr/worker.py` | `_rpc_update_config()` の変更を `transcription_service`・`scheduler`・`realtime_manager`・`admission`・`model_manager` へ完全伝播し、適用失敗時に `offline_mode` を含む全状態をロールバック | **CLOSED** |
| **B-04** | `asr/realtime.py` | `_run_vad_chunks_sync` / `_run_vad_flush_sync` で `self._admission.vad_slot(timeout_seconds=2.0)` を `self._lock` の**外側**で取得してからロック取得・`closed`/`epoch`/`generation` 再検証を行う順序へ是正し、ロック保持中の待機によるデッドロック/飢餓を排除 | **CLOSED** |
| **B-05** | `asr/worker.py` | ワーカー側リアルタイムセッション生成・破棄時の VAD セッション解放およびエラー時クリーンアップを強化 | **CLOSED** |
| **B-06** | `asr/preprocessor.py`, `asr/service.py` | `probe_media()`・`_stream_ffmpeg_pcm_16k_mono()`・`stream_pcm_16k_mono()` に `use_default_semaphore: bool = True` を追加し、すでに `self._admission.async_ffmpeg_slot()` を保持する `service.py` からは `use_default_semaphore=False` を渡して二重セマフォ取得を解消 | **CLOSED** |
| **B-07** | `deploy/compose/compose.asr.yaml` | 独立 ASR ワーカーサービスの環境変数・リソース上限・ヘルスチェック・RPC バインド設定の整合性を強化 | **CLOSED** |
| **B-08** | `tests/test_kanaria_asr.py` | `SharedSileroVadModel.active_sessions == 0`（HTTP 正常系 + `TIMEOUT`/`AUDIO_TOO_LONG` 早期エラー系）およびワーカー `_rpc_update_config` 伝播/ロールバックの回帰テストを追加 | **CLOSED** |

### 3.3 Reviewer C（`R11-C-01`〜`R11-C-05`）

| ID | 対象ファイル | 指摘内容と是正（`b0d28c86`） | 状態 |
| --- | --- | --- | --- |
| **R11-C-01** | `asr/worker.py` | `_resolve_rt_owner()` で `user_id == ""`（空ユーザー）および同一テナント内他ユーザー・他テナントからのアクセスをすべて `PERMISSION_DENIED` で拒否するよう厳格化 | **CLOSED** |
| **R11-C-02** | `api/asr_routes.py`, `asr/worker.py` | 永続設定オーバーライド（`config_state_path`）の再起動後復元と、2 回目以降の `PATCH` 適用時に先行オーバーライドが上書き消失しないマージ永続化を修正 | **CLOSED** |
| **R11-C-03** | `asr/rpc_client.py`, `asr/worker.py` | RPC リクエスト署名・エラーコード変換・機微情報非露出の境界を強化 | **CLOSED** |
| **R11-C-04** | `deploy/compose/compose.asr.yaml` | 隔離ネットワーク・非 root 実行・RPC 認証鍵注入のセキュリティ設定を整合 | **CLOSED** |
| **R11-C-05** | `tests/test_kanaria_asr.py` | `_resolve_rt_owner`（空 `user_id` / 同一テナント他ユーザー / 他テナント拒否）および再起動跨ぎ＋2 回目 `PATCH` 永続オーバーライド保持の回帰テストを追加 | **CLOSED** |

## 4. Stage F Round 2 独立再監査結果（Final Code HEAD `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`）

- Reviewer A / B / C 全 3 名が `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82` の全修正差分および回帰テスト結果を再検証し、**P0 = 0 / P1 = 0 / P2 = 0 / リグレッション = 0** を確認しました。
- Wave 9 の 34 件（`23182131` で全件是正済み）および R11 の P1/P2 12 件 + 7-F + Stage F Round 1 の 20 件すべてが `CLOSED` となっています。
- 最終独立レビュー判定: **3/3 レビュアー `PASS_0_P0_P1_P2`**。
