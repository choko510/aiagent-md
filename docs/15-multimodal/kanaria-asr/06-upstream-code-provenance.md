# Kanaria Native ASR アップストリームコード出所・帰属台帳

- **最終実装コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

本台帳は、Kanaria Native ASR サブシステムにおいてアップストリームのオープンソース実装から選択的に数式・アルゴリズム・テンソル契約を参照・再実装した箇所の出所 (Provenance) とライセンス帰属を正確に記録する。

## 1. 選択的再利用マッピング

| 自リポジトリファイル | 対象クラス / 関数 | アップストリームリポジトリ | 参照元ファイル & 固定コミット SHA | ライセンス | 再利用内容 |
| :--- | :--- | :--- | :--- | :--- | :--- |
| `backend/packages/multimodal/src/aiagent_multimodal/asr/fbank.py` | `KaldiFbankExtractor` | `Parakeet-Inc/Parapper-ASR` (`https://github.com/Parakeet-Inc/Parapper-ASR`) | `crates/parapper-models/src/asr/frontend/kaldi.rs` @ `88f91f47b455d60bb4bba8e6362e25aaa4324c65` | MIT | 16 kHz / 80 次元 Kaldi ログメルフィルタバンク（`snip_edges=False` 半サンプル対称反射パディング、`len==1` 境界処理、フレーム別直流除去、`0.97` プリエンファシス `x[0] *= 0.03`、float64 計算 Povey 窓の float32 キャスト、Kaldi メル尺度 `1127 * ln(1 + f / 700)`、512 点 rFFT パワースペクトル、`ln(max(E, eps))`）を Pure-NumPy で再実装 |
| `backend/packages/multimodal/src/aiagent_multimodal/asr/kanaria.py` | `PredictorCache`, `KanariaAsrProvider._decode_greedy`, `KanariaAsrProvider._decode_beam_search` | `Parakeet-Inc/Parapper-ASR` (`https://github.com/Parakeet-Inc/Parapper-ASR`) | `crates/parapper-models/src/asr/decoder/rnnt/frame_search.rs` @ `88f91f47b455d60bb4bba8e6362e25aaa4324c65` | MIT | 初期コンテキスト `(-1, 0)`・`max_symbols_per_frame=1` によるフレーム同期 RNN-T Greedy / Beam 探索アルゴリズム、およびトークンコンテキストをキーとする LRU 予測器出力キャッシュ (`PredictorCache`) を Python/NumPy で再実装 |
| `backend/packages/multimodal/src/aiagent_multimodal/asr/vad.py` | `SileroVadOnnx` | `snakers4/silero-vad` (`https://github.com/snakers4/silero-vad`) | `src/silero_vad/data/silero_vad.onnx` テンソルインターフェース @ `63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01` | MIT | 16 kHz 512 サンプルチャンク + 64 サンプルローリングコンテキスト (計 576 サンプル)、入力テンソル (`input`, `state`, `sr`)、出力テンソル (`output`, `stateN`)、および LSTM 状態形状 `(2, 1, 128)` の ONNX Runtime 推論契約を純粋 Python/NumPy で実装 |

## 2. 非再利用方針

- `Parakeet-Inc/Parapper-ASR` のコードベース全体や Rust クレート群はコピー・移植・ビルド依存していない。
- `snakers4/silero-vad` の PyTorch パッケージ (`torch` / `torchaudio`) には依存せず、公開 ONNX テンソル契約のみを実装している。
- すべてのファイル先頭および関連クラスの docstring 内に、参照元パス・固定コミット SHA・MIT ライセンス表記を明記済みである。

## 3. ライセンス帰属表記 (MIT License Attribution)

### Parakeet-Inc/Parapper-ASR (MIT License)
- **Copyright**: Copyright (c) Parakeet-Inc (`https://github.com/Parakeet-Inc/Parapper-ASR`, commit `88f91f47b455d60bb4bba8e6362e25aaa4324c65`)
- **Permission**: Permission is hereby granted, free of charge, to any person obtaining a copy of the software and associated documentation files, to deal in the software without restriction, including without limitation the rights to use, copy, modify, merge, publish, distribute, sublicense, and/or sell copies of the software, subject to retaining the copyright notice and permission notice.

### snakers4/silero-vad (MIT License)
- **Copyright**: Copyright (c) Silero Team (`https://github.com/snakers4/silero-vad`, commit `63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`)
- **Permission**: MIT License の条件に基づき ONNX モデルインターフェースおよび事前学習済み ONNX 重みを利用。
