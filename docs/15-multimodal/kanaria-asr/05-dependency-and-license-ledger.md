# Kanaria Native ASR 依存関係・ライセンス台帳

- **最終実装コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **基準コミット (Base SHA)**: `64cc9948cdb4f5ebab8084e2358809a7da663ceb`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

## 1. 追加・更新された依存パッケージ一覧

| 配置箇所 | パッケージ / ツール | バージョン / 指定 | 用途 | 必須 / オプション |
| :--- | :--- | :--- | :--- | :--- |
| `backend/packages/multimodal/pyproject.toml` (`[project.optional-dependencies].asr`) | `numpy` | `>=2.0,<3` | Kaldi Fbank 抽出・PCM 処理・RNN-T 探索 | オプション extra (`asr`) |
| `backend/packages/multimodal/pyproject.toml` (`[project.optional-dependencies].asr`) | `onnxruntime` | `>=1.24.4` | Kanaria / Silero VAD CPU ONNX 推論 | オプション extra (`asr`) |
| `backend/pyproject.toml` (`[dependency-groups].dev`) | `onnxruntime` | `>=1.24.4` | ローカルテスト・型チェック・ベンチマーク用 | 開発依存のみ |
| `backend/uv.lock` | `onnxruntime` | `1.32.0` | ロック済み CPU ホイール | ロックファイル |
| `backend/uv.lock` | `flatbuffers` | `25.12.19` | `onnxruntime` 推移的依存 | ロックファイル |
| `deploy/docker/Dockerfile.asr` | `ffmpeg` (Debian APT) | Debian slim 既定 | 圧縮音声・動画デコードおよび `swresample` | ASR 専用イメージのみ |

## 2. ライセンス互換性台帳

| コンポーネント | 配布元 / アップストリーム | ライセンス | 配布形態 | 適合性・注意事項 |
| :--- | :--- | :--- | :--- | :--- |
| `onnxruntime` (`1.32.0`) | Microsoft (`microsoft/onnxruntime`) | MIT | Python ホイール (PyPI) | 商用・OSS とも完全互換。著作権表示を保持 |
| `flatbuffers` (`25.12.19`) | Google (`google/flatbuffers`) | Apache-2.0 | Python ホイール (PyPI) | 互換 |
| `numpy` | NumPy Developers | BSD-3-Clause | Python ホイール (PyPI) | 互換 |
| `Kanaria v1.0` 重み (`onnx/v1_0/*`) | `Parakeet-Inc/kanaria` (`fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`) | Apache-2.0（ModernBERT-Ja-70M MIT 表記あり） | 実行時ダウンロード（Git/イメージ非同梱） | 互換。Apache-2.0 および ModernBERT-Ja-70M MIT 帰属を文書化 |
| `Parapper-ASR` 参照アルゴリズム | `Parakeet-Inc/Parapper-ASR` (`88f91f47b455d60bb4bba8e6362e25aaa4324c65`) | MIT | 選択的アルゴリズム再実装 | 互換。ソース内コメントおよび `06-upstream-code-provenance.md` に帰属を明記 |
| `Silero VAD v6.3` (`silero_vad.onnx`) | `snakers4/silero-vad` (`63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`) | MIT | 実行時ダウンロード（Git/イメージ非同梱） | 互換 |
| `ffmpeg` (Debian APT パッケージ) | Debian / FFmpeg Project | **LGPL-2.1+ / GPL-2.0+ / GPL-3.0+**（Debian ビルド構成に依存） | `Dockerfile.asr` 内でサブプロセス実行（動的リンクなし） | Python コードとは独立した CLI サブプロセス (`subprocess.Popen`) として呼び出し。再配布イメージには Debian パッケージの著作権表記 (`/usr/share/doc/ffmpeg/copyright`) が保持される |

## 3. 重量級ランタイム非混入およびバイナリ非同梱の保証

- **GPU / CUDA / PyTorch / NeMo ゼロ保証**: `pyproject.toml`, `uv.lock`, `Dockerfile.asr` のいずれにも `torch`, `torchaudio`, `nemo_toolkit`, `nvidia-*`, `onnxruntime-gpu`, `cuda` 依存は一切含まれない。
- **Git リポジトリおよび標準 Docker イメージへの重み非同梱**:
  - `.onnx` / モデル重みバイナリは Git に一切コミットしない。
  - `deploy/docker/Dockerfile.asr` を含むすべての Docker イメージにモデル重みを焼き込まず、実行時に外部マウントされた永続ボリューム (`/var/lib/aiagent/asr-models`) へキャッシュまたは事前配置する。
- **ASR 無効環境への影響ゼロ**: `onnxruntime` はオプショナル extra かつ遅延 import であり、未インストール環境でも `aiagent_multimodal.asr` の import および他のマルチモーダル機能は完全に動作する。
