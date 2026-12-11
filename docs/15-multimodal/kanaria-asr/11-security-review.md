# Kanaria Native ASR セキュリティレビュー & 脅威モデル

- **対象 PR**: `#175`
- **Base SHA (`origin/main` PR `#172` マージ後)**: `6543ca616085341728547f4cae7e5ae559479335`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **更新日**: `2026-12-11`
- **検証対象ファイル**: `asr_routes.py`, `worker.py`, `rpc_client.py`, `admission.py`, `model_manager.py`, `service.py`, `preprocessor.py`, `agent_bridge.py`, `contracts.py`, `compose.asr.yaml`

## 1. 脅威モデル概要

Kanaria Native ASR は外部ユーザー由来の音声・動画メディア、WebSocket バイナリストリーム、API〜ワーカー間の内部 RPC、モデルダウンロード URL、および LLM エージェントへの転写テキスト引き渡しを扱うため、以下の 7 領域を主要脅威面として設計・検証しました。

1. 管理系 API の権限昇格・不正設定変更
2. API ↔ **isolated ASR worker service** 間の内部 RPC なりすまし・改ざん・暗黙フォールバック
3. WebSocket 認証バイパス・CSWSH・リアルタイムセッション越境操作・メモリ枯渇 DoS
4. マルチテナント / 同一テナント内ユーザー間の転写キャッシュ・ジョブ漏洩
5. モデル取得時の SSRF・DNS リバインディング TOCTOU・改ざんモデル読み込み
6. 悪意あるメディアファイル・パストラバーサル・FFmpeg サブプロセス枯渇・スプール枯渇
7. 内部エラー情報漏洩・意図しない外部クラウド API 送信・音声経由プロンプトインジェクション

## 2. 実装済みセキュリティコントロール（Independent Review & Stage F 検証済み）

### 2.1 Fail-Closed オペレータ RBAC と Docker `_FILE` シークレット（`asr_routes.py`）

以下の管理・運用系エンドポイントには `_operator_scope` 依存関数を適用し、条件を満たさない場合は **必ず fail-closed で HTTP `403 {"error": "OPERATOR_REQUIRED"}`** を返します。

- `PATCH /v1/asr/config`
- `POST /v1/asr/models/{model_id}/download`
- `DELETE /v1/asr/models/{model_id}`
- `GET /v1/asr/metrics`

認可経路は以下の優先順で評価されます:
1. `build_asr_router(..., operator_auth=...)` に認可コールバックが渡された場合、**厳密に `decision is True` のみ許可**（真偽値以外の truthy 値や例外送出時も fail-closed で `403`）
2. 認証済みスコープの `is_operator` が真
3. 認証済みスコープの `role` が `"admin"` または `"operator"`（大文字小文字を正規化）
4. `aiagent_core.config.secret("AIAGENT_ASR_OPERATOR_TOKEN")`（`AIAGENT_ASR_OPERATOR_TOKEN_FILE` の Docker Secrets 読込に対応）で解決した非空トークンと、リクエストヘッダ `X-ASR-Operator-Token` が `hmac.compare_digest()` で定数時間一致

### 2.2 HMAC-SHA256 内部 RPC 認証・ネットワーク隔離・Fail-Closed（`rpc_client.py`, `worker.py`, `compose.asr.yaml`）

- **認証付き内部 RPC**: `aiagent_core.rpc.RpcServer` / `RpcClient` による 32 バイト以上鍵の HMAC-SHA256 署名検証を全 19 個の `asr.*` メソッドに強制し、許可 caller を `{"api"}` に限定。鍵は Docker Secrets（`AIAGENT_API_ASR_RPC_KEY_FILE` / `AIAGENT_ASR_WORKER_RPC_KEYS_FILE`）から `aiagent_core.config.secret` 経由で読込。
- **ネットワーク隔離 & コンテナハードニング**: `asr-worker` は内部 `rpc` ネットワークのみ接続（ポート `9110` はホスト非公開）、`read_only: true`, `cap_drop: [ALL]`, `no-new-privileges:true`, 非 root `10001:10001` で稼働。
- **インプロセスへの暗黙フォールバック禁止**: `execution_mode == "worker"` 時はワーカー接続失敗・認証失敗・鍵未設定であってもインプロセス推論へフォールバックせず、`WORKER_UNAVAILABLE` (HTTP 503) で fail-closed とする。

### 2.3 WebSocket 事前認証チケット・CSWSH・リアルタイム所有権検証（`asr_routes.py`, `worker.py`, `rpc_client.py`）

- **`accept()` 前の厳格検証**: 禁止クエリパラメータ (`tenant_id`, `user_id`, `ticket`) の即拒否 (`1008`)、Same-Origin (`Origin` vs `Host`) 検証、`POST /v1/asr/realtime/ticket`（レート制限＋ストア上限付き）で発行した単回使用 60 秒 TTL SHA-256 チケット消費、`256 KiB` フレーム上限超過時の `1009` 切断。
- **厳格な非空 `user_id` + テナント所有権検証**: `RemoteAsrClient` の `rt_push` / `rt_reset` / `rt_finish` / `rt_close` は非空 `user_id: str` を必須化し、ワーカー側 `_resolve_rt_owner()` は `owner is None or owner[0] != tenant_id or not user_id or owner[1] != user_id` を強制して同一テナント内の他ユーザーセッション操作を完全に遮断。

### 2.4 マルチテナント分離・16 フィールド重複排除キー・サニタイズエラー（`service.py`, `contracts.py`, `worker.py`）

- **16 フィールド `_DedupKey`**: テナント・ユーザー・コンテンツ SHA-256 に加え、プロバイダ/モデル/バージョン/言語/デコード/ビーム幅/精度/VAD 設定/トラック番号まで含め、別ユーザー間や設定差分間のキャッシュ混線を防止。
- **所有権分離**: ジョブ取得・SSE 購読・キャンセルはすべて `(tenant_id, user_id)` 一致を必須とし、不一致時は存在を漏らさない `404 NOT_FOUND` を返却。
- **公開エラーサニタイズ (`AsrError.to_public_dict()`)**: 内部ファイルパス・スタックトレース・生例外詳細を外部 HTTP レスポンスや SSE/WS イベントへ露出せず、構造化コード・公開メッセージ・`retryable`・許可された `retryAfterSeconds` 等のみを返却。

### 2.5 モデルダウンロード SSRF / DNS リバインディング防御 & 動的オフライン強制（`model_manager.py`）

- HTTPS (`443` のみ)・公式ホスト許可リスト・パブリック IP 限定に加え、`_PinnedHTTPSConnection` / `_PinnedHTTPSHandler` により DNS 解決済み IP へ直接接続（TLS SNI・`Host` 維持）し、リダイレクト各ホップで再検証して DNS リバインディング TOCTOU を根絶。
- SHA-256 検証＋`os.replace()` 原子配置、参照カウント使用中削除保護、動的 `set_offline_mode(True)` 時の進行中ダウンロード中断を実装。

### 2.6 メディア取り込み・FFmpeg サブプロセス・スプール DoS 強化（`preprocessor.py`, `admission.py`, `worker.py`, `asr_routes.py`）

- **パス検証 & 尺検証**: `validate_media_path()` による NUL・先頭ハイフン・パストラバーサル・非通常ファイル拒否、許可拡張子検証、プローブ時およびストリーミング読取ループ内の双方での `max_audio_duration_seconds` 強制。
- **FFmpeg サブプロセス隔離**: `shell=False`, `start_new_session=True`, `-nostdin`, **`-protocol_whitelist file`**, **`-threads 1`**, `AsrAdmissionController` による同時 FFmpeg プロセス数制限、`selectors` ポーリングによるタイムアウト・キャンセル監視、有界 4 KiB stderr ドレイン、異常時のプロセスグループ `SIGKILL`。
- **事前スプール予約**: API・ワーカーの双方で `max_input_bytes` (64 MiB) と `max_spool_bytes` (96 MiB) を事前予約ベースで強制し、同時アップロードによるスプール枯渇（tmpfs 128 MiB 超過）を防止。

### 2.7 外部フォールバック禁止 & プロンプトインジェクション境界（`contracts.py`, `agent_bridge.py`）

- **外部クラウド送信の既定禁止**: `allow_external_fallback=False` が既定であり、明示的オプトインなしに外部クラウド ASR へ送信しない。
- **`<untrusted_asr_transcript>` フレーミング & 同意ゲート付きメモリ**: `TranscriptionResult.untrusted_data=True` および `format_transcript_for_agent()` の `untrustedData: True`・`<untrusted_asr_transcript>` 境界タグ・機密パターンリダクション・厳密な `max_chars` 予算制限により、音声由来の指示注入を遮断。さらに `to_memory_chunks()` は明示的な保存同意ゲートを経た場合のみメモリチャンク化を許可する。
