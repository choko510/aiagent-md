# Kanaria Native ASR 認識精度・公式実装パリティ検証レポート

- **検証対象コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

本レポートでは、本実装 (`aiagent_multimodal.asr`) と公式 Kanaria リファレンス実装との間で実測したパリティ検証結果と、アップストリーム公式評価 (`asr-ja-bench`) の位置づけを明確に分離して記録する。未計測のコーパス数値は一切推測・記載しない。

## 1. 公式リファレンス実装とのパリティ実測結果 (Wave 8)

`kanaria-v1.0-int8` (`fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`) を用い、Greedy デコーディングおよび Beam Search (`beam_width=4`) の双方で、本実装の Pure-NumPy Kaldi Fbank + RNN-T デコーダ出力と公式 Kanaria リファレンス実装の出力を比較した。

| テスト音声 | ライセンス / 条件 | 公式リファレンス実装との一致率 | 認識結果・CER 所見 |
| :--- | :--- | :--- | :--- |
| `nihongo_16k.wav` | CC0（短文日本語） | **100% 完全文字一致**（Greedy & Beam `w=4`） | 出力: `日本語` / CER **`0.00%`** |
| `tachibana_10s_16k.wav` | CC BY-SA 4.0（Wikipedia 朗読 10 秒） | **100% 完全文字一致**（Greedy & Beam `w=4`） | 音韻読み誤り **0 件**。アラビア数字表記の Wikipedia 原文との機械比較では strict CER `51.35%` / flex CER `50.00%` だが、これは Kanaria モデル本来の漢数字出力仕様による表記差であり、公式実装と 1 文字の差異もない |
| `15 dB SNR` 雑音重畳音声 | 合成ノイズ重畳 | **公式実装と一致** | 1 文字置換のみ（`デ → リ`） |
| 無音音声 (`silence`) | ゼロ波形 / 低エネルギー | **100% 一致** | 出力: 空文字列 `""` / CER **`0.00%`**（無音高速パスによりハルシネーションゼロ） |

### パリティ検証の結論
- Pure-NumPy `KaldiFbankExtractor` の `snip_edges=False` 反射パディング・プリエンファシス (`x[0] *= 0.03`)・Povey 窓、および `KanariaAsrProvider` の初期コンテキスト `(-1, 0)`・`max_symbols_per_frame=1` は、公式 Kanaria v1.0 リファレンス実装と Greedy / Beam (`w=4`) の両モードで **100% 完全文字一致** を達成している。

## 2. アップストリーム公式ベンチマークとの分離および External Gate

- モデル自体の広域コーパス精度評価（アップストリーム `Parakeet-Inc/kanaria` が参照する `asr-ja-bench` / `jacer` 系の複数データセット: JSUT, CommonVoice, ReazonSpeech, TedXJP 等）については、本環境では対象コーパスを用いた網羅評価を実行していないため、本ドキュメント内にコーパス別 CER 数値を転記・捏造しない。
- 本実装パイプライン全体（FFmpeg 前処理 + Silero VAD v6.3 + Kanaria INT8/FP32）を通じた `asr-ja-bench` / `jacer` 網羅精度評価は、**External Gate** として別フェーズの CI / 評価環境にて実施・追跡する。
