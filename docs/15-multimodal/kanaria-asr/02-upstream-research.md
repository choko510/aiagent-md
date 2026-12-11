# Kanaria Native ASR アップストリーム技術調査

- **最終実装コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **基準コミット (Base SHA)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

本ドキュメントでは、Kanaria Native ASR 統合にあたり精査した 5 つのアップストリームプロジェクトの固定リビジョン、ライセンス、技術仕様、および採否理由を記録する。

## 1. Kanaria v1.0 (`Parakeet-Inc/kanaria`)

- **URL**: `https://huggingface.co/Parakeet-Inc/kanaria`
- **固定リビジョン**: タグ `v1.0` / コミット SHA `fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`
- **ライセンス**: Apache-2.0（事前学習ベースに関する ModernBERT-Ja-70M MIT ライセンス表記あり）
- **アーキテクチャ仕様**:
  - **モデル構造**: Stateless RNN-T / Conformer（FastConformer 系の 17 層エンコーダ + ステートレス予測器 + ジョイナ）
  - **入力特徴量**: 16 kHz モノラル音声に対する 80 次元 Kaldi ログメルフィルタバンク (`frame_length=25ms`, `frame_shift=10ms`, `low_freq=20Hz`, `high_freq=7600Hz`, `preemph=0.97`, Povey 窓, `snip_edges=False`, CMVN なし)
  - **時間サブサンプリング**: エンコーダで 4 倍サブサンプリング（フレームストライド `40 ms`）
  - **デコーダ / 語彙仕様**:
    - `context_size = 2`
    - 初期デコーダコンテキスト: `(-1, 0)`（`model.json` の `decoder_initial_context` と一致）
    - 語彙サイズ: `5,238` トークン（`<blk> = 0`, `<unk> = 5222`, `<sos/eos> = 5223`）
    - 1 フレームあたり最大シンボル数: `max_symbols_per_frame = 1`
  - **提供フォーマット**: `onnx/v1_0/` 配下に INT8 量子化エンコーダ (`encoder.q8.onnx`, 264.4 MB) および FP32 エンコーダ (`encoder.onnx`, 1.03 GB)、共通 `decoder.onnx` / `joiner.onnx` / `tokens.txt` / `model.json` が公開されている。
- **スコープ外事項**: 同系統の `Haas-ja-v1.0` は本 PR の対象外（Explicitly Out of Scope）とし、日本語ネイティブ ASR の既定モデルとして `kanaria-v1.0-int8` のみを採用する。

## 2. Parapper-ASR (`Parakeet-Inc/Parapper-ASR`)

- **URL**: `https://github.com/Parakeet-Inc/Parapper-ASR`
- **固定リビジョン**: コミット SHA `88f91f47b455d60bb4bba8e6362e25aaa4324c65`
- **ライセンス**: MIT
- **活用方針（選択的アルゴリズム再利用）**:
  - リポジトリ全体や Rust バイナリを移植・依存するのではなく、Kanaria v1.0 との数値的・アルゴリズム的完全一致 (Parity) を保証するために、以下の 2 箇所の数式および探索アルゴリズムのみを選択的に Python/NumPy へ再実装した:
    1. `crates/parapper-models/src/asr/frontend/kaldi.rs` — Kaldi Fbank の厳密な `snip_edges=False` 反射パディング、直流除去、プリエンファシス (`x[0] *= 0.03`)、float64 Povey 窓の float32 キャスト、Kaldi メル尺度 (`1127 * ln(1 + f / 700)`)。
    2. `crates/parapper-models/src/asr/decoder/rnnt/frame_search.rs` — 初期コンテキスト `(-1, 0)` を用いたフレーム同期 RNN-T デコーディングおよび予測器出力キャッシュ (`PredictorCache`)。

## 3. Silero VAD v6.3 (`snakers4/silero-vad`)

- **URL**: `https://github.com/snakers4/silero-vad`
- **固定リビジョン**: コミット SHA `63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`
- **ライセンス**: MIT
- **技術仕様**:
  - 単一 ONNX ファイル `src/silero_vad/data/silero_vad.onnx`（サイズ `2,204,103 B` / `2.10 MiB`）
  - 16 kHz・512 サンプル (32 ms) チャンクに 64 サンプルのローリングコンテキストを前置した 576 サンプル入力 (`input`), LSTM 状態 (`state`, shape `(2, 1, 128)`), サンプリングレート (`sr`) を受け取り、`output` (発話確率) と `stateN` (更新状態) を返す。
  - PyTorch を一切不要とし、`onnxruntime` + `numpy` のみで超軽量・高精度な発話区間検出を実現できるため採用した。

## 4. ONNX Runtime `v1.32.0` (`microsoft/onnxruntime`)

- **URL**: `https://github.com/microsoft/onnxruntime`
- **固定リビジョン**: タグ `v1.32.0` / コミット SHA `fab30a46491a40f5e4c968b80e8a59acbbb91b53`
- **ライセンス**: MIT
- **配布サイズ**: PyPI 公式 CPU ホイール `26.49 MiB` (`linux/x86_64`), `22.12 MiB` (`linux/aarch64`)
- **評価結果**:
  - `CPUExecutionProvider` のみで動作し、GPU / CUDA / PyTorch / NeMo を一切要求しない。
  - `SessionOptions` によりセッション単位でスレッド数 (`intra_op_num_threads`, `inter_op_num_threads`) およびメモリ管理 (`enable_cpu_mem_arena`, `enable_mem_pattern`) を緻密に制御できるため、低リソース CPU コンテナでの常用に最適。

## 5. sherpa-onnx `v2.0.4` (`k2-fsa/sherpa-onnx`)

- **URL**: `https://github.com/k2-fsa/sherpa-onnx`
- **固定リビジョン**: タグ `v2.0.4` / コミット SHA `4d40f91e0ddedf4bc7937aee5a2ca5862785a745`
- **ライセンス**: Apache-2.0
- **不採用理由**:
  - `sherpa-onnx` は汎用 C++ ラッパーとして優れているが、以下の理由により今回は直接 `onnxruntime` + Pure-NumPy Kaldi Fbank を採用した:
    1. **Kanaria 固有仕様への厳密適合**: Kanaria v1.0 の `decoder_initial_context=(-1, 0)`、5,238 語彙検証、`model.json` ベースの I/O テンソル契約検証をブラックボックス化せずに完全制御できる。
    2. **メモリ制御と軽量性**: エンコーダ・デコーダ・ジョイナ・Silero VAD ごとに非対称な ORT `SessionOptions`（特に `enable_cpu_mem_arena=False` と `malloc_trim(0)`）を直接制御でき、バイナリ依存・ネイティブクラッシュ面を最小化できる。
    3. **デバッグ・監査容易性**: Fbank・RNN-T 探索・キャンセル制御がすべて純粋な Python/NumPy + 標準 ORT API で完結し、単体テストとセキュリティ監査が容易。
