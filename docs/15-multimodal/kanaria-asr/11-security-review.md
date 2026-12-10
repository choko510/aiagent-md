# Kanaria Native ASR セキュリティレビュー & 脅威モデル

- **対象 PR**: `#175`
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **作成日**: `2026-12-11`
- **検証対象ファイル**: `asr_routes.py`, `model_manager.py`, `service.py`, `preprocessor.py`, `agent_bridge.py`

## 1. 脅威モデル概要

Kanaria Native ASR は外部ユーザー由来の音声・動画メディア、WebSocket バイナリストリーム、モデルダウンロード URL、および LLM エージェントへの転写テキスト引き渡しを扱うため、以下の 6 領域を主要脅威面として設計・検証しました。

1. 管理系 API の権限昇格・不正設定変更
2. WebSocket 認証バイパス・CSWSH（Cross-Site WebSocket Hijacking）・メモリ枯渇 DoS
3. マルチテナント / 同一テナント内ユーザー間の転写キャッシュ漏洩
4. モデル取得時の SSRF・DNS リバインディング TOCTOU・改ざんモデル読み込み
5. 悪意あるメディアファイル・パストラバーサル・FFmpeg サブプロセス枯渇
6. 意図しない外部クラウド API 送信および音声経由プロンプトインジェクション

## 2. 実装済みセキュリティコントロール（Independent Reviewer C 検証済み）

### 2.1 Fail-Closed オペレータ RBAC（`asr_routes.py`）

以下の管理・運用系エンドポイントには `_operator_scope` 依存関数を適用し、条件を満たさない場合は **必ず fail-closed で HTTP `403 {"error": "OPERATOR_REQUIRED"}`** を返します。

- `PATCH /v1/asr/config`
- `POST /v1/asr/models/{model_id}/download`
- `DELETE /v1/asr/models/{model_id}`
- `GET /v1/asr/metrics`

認可経路は以下の優先順で評価されます:
1. `build_asr_router(..., operator_auth=...)` に明示的な認可フックが渡された場合、その戻り値（`False` なら `403`）
2. 認証済みスコープの `is_operator` が真
3. 認証済みスコープの `role` が `"admin"` または `"operator"`（大文字小文字を正規化）
4. 環境変数 `AIAGENT_ASR_OPERATOR_TOKEN` が非空かつ、リクエストヘッダ `X-ASR-Operator-Token` と `hmac.compare_digest()` で定数時間一致

また `PATCH /v1/asr/config` は `copy.deepcopy(self._config)` 上で `validate()` に成功した場合のみコミットするため、部分更新による設定破壊を防ぎます。

### 2.2 WebSocket 事前認証チケット & CSWSH / フレーム上限防御（`asr_routes.py`）

`WS /v1/asr/realtime` では **`await websocket.accept()` を呼ぶ前に** 以下の全チェックを実施し、違反時は即座に `await websocket.close(code=1008)` で拒否します。

- **単回使用チケット発行**: `POST /v1/asr/realtime/ticket`（通常認証 `scope` 必須）が `secrets.token_urlsafe(32)` を生成し、サーバ側 `_RealtimeTicketStore` には **SHA-256 ダイジェストのみ** を `(tenant_id, user_id, expires_at)` と共に保持（TTL **60 秒**、消費時に `pop` してリプレイ不可）。
- **チケット伝達経路の厳格化**: `Sec-WebSocket-Protocol`（`asr-ticket.<token>`）または `x-asr-ticket` ヘッダのみ受理。クエリパラメータに `tenant_id` / `user_id` / `ticket` が含まれる場合は、ヘッダに有効チケットがあっても即拒否（ログ・プロキシへの漏洩およびなりすましを根絶）。
- **Same-Origin 検証**: `Origin` ヘッダが存在する場合、`_is_same_origin_ws(origin_header, host_header)` で `http`/`https` スキームと `Host` 一致を検証し、クロスオリジン接続（CSWSH）を遮断。
- **フレームサイズ上限**: 受信したバイナリフレームまたは UTF-8 テキストフレームが `_MAX_WS_FRAME_BYTES`（**262,144 バイト / 256 KiB**）を超えた場合、WebSocket Close Code **`1009`**（Message Too Big）で切断。

### 2.3 マルチテナント・同一テナント内ユーザー分離（`service.py` / `realtime.py` / `asr_routes.py`）

- **重複排除キャッシュ分離**: `TranscriptionService` の `_DedupKey` は以下の 9 要素タプルで構成され、同一テナント内であっても別ユーザー（`user_id` 違い）やモデルバージョン違いのキャッシュ共有を完全に防止します。
  - `(tenant_id, user_id, content_sha256, provider_id, model_id, model_version, language, decoding_mode, audio_track_index)`
- **ジョブ参照・キャンセル分離**: `GET /v1/asr/transcriptions/{job_id}` および `POST /v1/asr/transcriptions/{job_id}/cancel` は `(tenant_id, user_id)` で所有権を照合し、不一致時は存在有無を漏らさない `404 NOT_FOUND` を返却。
- **リアルタイムセッション分離**: `RealtimeAsrSessionManager` は `(tenant_id, user_id, session_id)` で厳格に分離し、同時セッション数を上限管理。

### 2.4 モデルダウンロード SSRF & DNS リバインディング防御（`model_manager.py`）

- **スキーム & ポート制限**: `_validate_and_resolve_download_url()` は `https` のみ許可し、明示ポートが `None` または `443` 以外の場合は `AsrError(AsrErrorCode.SSRF_BLOCKED, ...)` で拒否。
- **ホスト許可リスト**: `DEFAULT_ALLOWED_DOWNLOAD_HOSTS`（Hugging Face / GitHub の公式ホスト群）のみ許可。
- **パブリック IP 限定**: 解決された全 IP アドレスがループバック・プライベート・リンクローカル・マルチキャスト・予約済み・未指定のいずれでもないことを検証。
- **DNS リバインディング TOCTOU 根絶**: `_PinnedHTTPSConnection` および `_PinnedHTTPSHandler` が、DNS 検証済みの IP アドレスへ直接 TCP 接続しつつ、TLS SNI（`server_hostname=hostname`）と HTTP `Host: hostname` ヘッダを維持。リダイレクトの各ホップ（最大 `MAX_REDIRECTS` 回）ごとに再検証・再ピンニングを実施。
- **整合性検証**: 一時ファイルへストリーム保存後、マニフェスト記載の SHA-256 ダイジェストを検証してから `os.replace()` でアトミック配置。使用中モデルの削除は拒否（`MODEL_IN_USE`）。

### 2.5 メディア取り込み・FFmpeg サブプロセス強化（`preprocessor.py` / `service.py` / `asr_routes.py`）

- **パス検証**: `validate_media_path()` により、NUL バイト、先頭ハイフン（引数インジェクション）、パストラバーサル、非通常ファイル、サイズ超過を拒否。
- **`audio_bytes` 拡張子・尺検証**: `service.py` の `audio_bytes` 経路では `metadata["extension"]` にパス区切り（`/`、`\`）・`..`・NUL バイトを禁止した上で `SUPPORTED_MEDIA_EXTENSIONS` 許可リストで厳格検証（違反時は `UNSUPPORTED_FORMAT`）。さらに `max_audio_duration_seconds` を事前プローブ時とストリーミング読取ループ内の双方で強制し、尺メタデータのない WebM/MKV/Ogg ストリームによる無制限実行を遮断（`AUDIO_TOO_LONG`）。
- **アップロード上限**: `POST /v1/asr/transcriptions` はチャンク単位で `max_input_bytes` を監視し超過時に即 `413`、0 バイト時に `400`、終了時に一時ファイルを確実に削除。
- **FFmpeg サブプロセス隔離**: `shell=False`、`start_new_session=True`、`-nostdin`、`-protocol_whitelist file,pipe` を強制し、`selectors` ポーリングによるタイムアウト・キャンセル監視、有界 stderr ドレイン、異常時のプロセスグループ `SIGKILL` を実装。

### 2.6 外部フォールバック禁止 & プロンプトインジェクション対策（`contracts.py` / `agent_bridge.py`）

- **外部クラウド送信の既定禁止**: `allow_external_fallback=False` が既定であり、明示的オプトインがない限り音声データが外部クラウド API へ送信されることはありません。
- **非信頼データ明示と文字数上限強制**: `TranscriptionResult.untrusted_data=True` および `format_transcript_for_agent()` の `untrustedData: True`・警告文により、転写テキストをエージェント指示として解釈しない契約を明示。さらに `max_chars` 予算を `formatted_segments` 追加前に判定することで、`segments` と `summaryText` の両方が厳密に `max_chars` 以内に収まります。
