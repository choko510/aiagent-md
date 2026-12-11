# Kanaria Native ASR 既知の制限事項

- **対象 PR**: `#175`（Draft）
- **Base SHA**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **Final Code HEAD**: `b0d28c868e615ff8907bfaa7dcbe7eb6cfdf8a82`
- **origin/main 統合コミット（PR `#172` `fbe044d5` マージ後）**: `6543ca616085341728547f4cae7e5ae559479335`
- **更新日**: `2026-12-11`

本ドキュメントでは、R11 ハードニング完了後の Kanaria Native ASR 実装における既知の制約および PR `#175` のスコープ境界を正直に明示します。

## 1. ローカルサンドボックスの Docker デーモン不在（CI での実コンテナ E2E 実行）

- 開発・検証用サンドボックス VM 内には Docker デーモンが存在しないため、ローカル環境では実コンテナ起動を伴う Docker ビルドおよび Compose 検証を直接実行できません。
- その代替として、独立 Python ASR ワーカー（dedicated Python ASR worker）と API 間の実マルチプロセス RPC 検証をローカルで実施したうえで、実 Docker コンテナによるプロダクト E2E（`Docker ASR Product E2E (Worker RPC + Real Kanaria INT8)` / `docker-asr-product-e2e`）を GitHub Actions CI に組み込んでいます。

## 2. ARM64 実機ベンチマークおよび大規模日本語 WER / CER コーパス評価

- サンドボックスおよび標準 CI ランナーは `x86_64` 環境であり、ARM64（`aarch64`: Apple Silicon Linux VM / AWS Graviton / Raspberry Pi 5 等）実機上での推論速度・ピーク RSS・長時間熱/メモリ特性は未実測です（外部ゲートとして管理）。
- 複数話者・多様な収録条件を含む公開大規模日本語コーパス（JSUT、CommonVoice ja、ReazonSpeech、TEDxJP 等）での正式な WER / CER 評価は外部評価ゲートとして残置しています。
- また、Kanaria v1.0 は数値を **漢数字表記**（例: `二〇二五年`、`三百円`）で出力する傾向があるため、アラビア数字ベースの評価では ITN（Inverse Text Normalization）有無を明記する必要があります。

## 3. CPU 専用 ONNX Runtime と長尺単一発話のピークメモリ

- 現行ランタイムは **CPU 専用 ONNX Runtime（`CPUExecutionProvider`）** のみを対象としており、CUDA / DirectML / CoreML 等の GPU アクセラレーションは対象外です。
- VAD 分割なしで 60 秒の単一クリップを直接エンコーダへ投入した場合、ピークメモリ（VmHWM）は **約 1.03〜1.38 GiB** に達します。本番パイプラインでは `SharedSileroVadModel` + `SileroVadSession` + `VadSegmenter`（既定 `vad_max_utterance_ms=25000`、最大 `55000` ms）により発話単位へ自動分割し、ピークメモリを抑制しています。

## 4. `ffmpeg` 不在環境での非 16 kHz WAV リサンプリング

- 16 kHz 以外のサンプルレートを持つ WAV ファイルは、`PATH` 上に `ffmpeg` が存在する環境では `swresample` 経由で 16 kHz モノラルへ変換します。
- `ffmpeg` 不在の最小環境のみ NumPy 線形補間（`resample_linear_f32`）へフォールバックします（`Dockerfile.asr` には `ffmpeg` を同梱）。

## 5. ジョブレジストリ・キャッシュ・チケットストアの単一ノード保持

- `TranscriptionService` のジョブレジストリ（`get_job` / `cancel_job`）、重複排除 LRU キャッシュ、およびリアルタイム WebSocket チケットストアは単一プロセス内のインメモリ保持です（設定オーバーライド `config_state_path` のみ JSON ファイルへ永続化）。
- 単一ノードのセルフホスティング構成（API + 独立 ASR ワーカーサービス）を前提としており、複数レプリカ間の分散ジョブ共有は今後の拡張スコープです。

## 6. 対象言語・モデルおよびクライアント UI / Rust クライアントのスコープ境界

- **日本語特化**: Kanaria v1.0 は日本語 ASR 専用であり、非日本語音声の汎用代替ではありません（非日本語リクエストへ Kanaria を暗黙適用しない契約を実装済み）。`Haas-ja-v1.0` はスコープ外です。
- **未サポートメタデータの非捏造**: モデルがネイティブ出力しない単語単位タイムスタンプや単語単位信頼度は捏造せず、セグメント単位のタイムスタンプのみ返却します。
- **UI / Rust クライアント操作は PR `#175` スコープ外**: Web UI 側の音声録音・文字起こし設定画面および Rust モバイル/デスクトップクライアント側の ASR コントロール統合は PR `#175` の対象外であり、後続 PR で実装します。
