# Kanaria Native ASR 既存アーキテクチャ監査 (Wave 0)

- **対象リポジトリ**: `choko510/aiagent-md`
- **基準コミット (Base SHA)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb` (`origin/main`)
- **最終実装コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

## 1. 既存 ASR・音声/動画文字起こしコードの有無

`origin/main` (`64cc9948cdb4f5ebab8084e2358809a7da663ceb`) 時点のコードベース全体を監査した結果、以下のとおり既存の ASR・音声文字起こし・FFmpeg 処理は一切存在しないことを確認した。

- **ASR エンジン / 音声認識クライアント**: `backend/packages/` 配下にローカル ASR、外部 ASR API 連携、VAD (Voice Activity Detection)、音声特徴量抽出 (Fbank / MFCC) の実装はゼロ。
- **動画音声抽出 / FFmpeg ラッパー**: `ffmpeg` / `ffprobe` を呼び出すコードや、音声コンテナのデコード処理はゼロ。
- **既存の `aiagent-multimodal` の責務**: PDF (`pdfplumber`)、画像 (`Pillow` + `ocr/tesseract.py`)、Office/CSV/XML 等の安全な取り込み (`blobstore.py`, `archive_gate.py`, `xml_gate.py`, `jail_executor.py`, `pipeline.py`, `verification.py`) に限定されており、音声・動画メディアの文字起こしパイプラインは未実装であった。

## 2. 既存バックエンド構造・マイグレーション・ADR 番号監査

| 項目 | `origin/main` 監査結果 | 本 PR (`#175`) の方針 |
| :--- | :--- | :--- |
| マルチモーダルパッケージ | `backend/packages/multimodal/src/aiagent_multimodal/` (`ocr/`, `parsers/`, `extraction/`, `provenance/`) | 既存の `ocr/` サブパッケージ構成に倣い、`aiagent_multimodal/asr/` サブパッケージを追加 |
| API ルーターマウント | `backend/packages/api/src/aiagent_api/app.py` にて各ドメインルーター (`multimodal_api.py` 等) を `app.include_router(...)` で登録 | `backend/packages/api/src/aiagent_api/asr_routes.py` を新設し、`app.py` への変更は最小限 (+2 行) に抑制 |
| DB マイグレーション | `backend/migrations/` に `0001`〜`0066` の 66 本が存在。オープン中 PR `#172` が `0067` を予約済み | **マイグレーション追加ゼロ**（ASR ジョブ状態・モデルキャッシュ・設定はインメモリおよびローカルキャッシュディレクトリで管理し、DB スキーマ衝突を完全回避） |
| ADR 連番 | `main` 上の最大 ADR 番号は `ADR-044` | 本設計の ADR 番号として **`ADR-045`** (`ADR-045-kanaria-native-asr.md`) を採番 |

## 3. オープン PR との競合監査および隔離境界

`origin/main` に対するオープン中 PR とのマージ競合および責務境界を事前監査した。

- **PR `#172` (`integration/x-connector-v2`)**: DB マイグレーション `0067` および X コネクタ関連パッケージを変更。本 PR では DB マイグレーションおよびコネクタ領域に一切触れない。
- **PR `#173` (`integration/unified-rust-client`)**: `docs/08-interfaces/` および各種クライアントディレクトリを変更。本 PR では以下のディレクトリを **厳格な隔離境界（完全無変更）** として保護した:
  - `device-client/`
  - `client-ui-rs/`
  - `web/`
  - `ui-shared/`
  - `ui-experiments/`
  - `docs/08-interfaces/`

## 4. 採用した拡張ポイント

Python-first アーキテクチャ方針に従い、既存システムへの侵襲を最小化する以下の 3 点を拡張ポイントとして採用した。

1. **コア ASR サブパッケージ (`backend/packages/multimodal/src/aiagent_multimodal/asr/`)**:
   - 契約・設定・Kaldi Fbank・モデル管理・Kanaria ONNX 推論・スケジューラ・Silero/Energy VAD・前処理 (WAV/FFmpeg)・サービス・動画連携・リアルタイムセッション・Agent Bridge・観測性・独立ワーカーを配置。
   - `onnxruntime` はオプショナル依存 (`aiagent-multimodal[asr]`) とし、トップレベル import を禁止（遅延 import）することで、ASR 無効環境でのメモリ・起動時間オーバーヘッドをゼロに維持。
2. **FastAPI ルーター (`backend/packages/api/src/aiagent_api/asr_routes.py` + `app.py` 2 行追加)**:
   - `/v1/asr/*` エンドポイントおよび WebSocket `/v1/asr/realtime` を提供し、既存の認証スコープ (`tenant_id`, `user_id`) と完全統合。
3. **オプトイン Docker / Compose オーバーレイ (`deploy/docker/Dockerfile.asr`, `deploy/compose/compose.asr.yaml`)**:
   - 標準のバックエンドイメージや既定 Compose 構成にモデル重みや FFmpeg を混入させず、必要な利用者のみが独立した専用 Python ASR ワーカーコンテナとして起動可能な設計とした。
