# Kanaria Native ASR モデルマニフェストおよびオフライン運用手順

- **最終実装コミット (HEAD)**: `231821316df7fc23571a1a32e9893a7d068217d3`
- **関連 PR**: `#175`
- **作成日**: `2026-12-11`

`backend/packages/multimodal/src/aiagent_multimodal/asr/model_manager.py` の `PINNED_MODELS` に固定された全モデルの正確なリビジョン、ファイルサイズ、SHA-256 チェックサム、およびダウンロード URL を以下に記載する。すべてのダウンロードは HTTPS・ホスト許可リスト・パブリック IP 検証・`.part` レジューム・全量 SHA-256 検証・原子置換 (`os.replace`) を経てキャッシュされる。

## 1. `kanaria-v1.0-int8`（既定モデル・合計 `273.72 MiB` / `287,011,439 B`）

- **リポジトリ**: `Parakeet-Inc/kanaria`
- **固定コミット SHA**: `fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`
- **ライセンス**: Apache-2.0

| ファイル名 | サイズ (Bytes) | SHA-256 | ダウンロード URL |
| :--- | ---: | :--- | :--- |
| `encoder.q8.onnx` | `264,416,316` | `462b7554baad4a64ec9272cfe5126904c296c5be7e6ca6ada9aa4709d33af115` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/encoder.q8.onnx` |
| `decoder.onnx` | `11,796,276` | `c707b1ec5a984187731492ffe7fdcf71d07c3100d00994df95407dd0814b456b` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/decoder.onnx` |
| `joiner.onnx` | `10,748,942` | `d5adbd7cc44de800307c89b55dfc3f6aa7888b071c553e367618c563d5f9071e` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/joiner.onnx` |
| `tokens.txt` | `45,861` | `591d1ef10411dda0bda1d01c3d7f17d3e6b9bdf4127b617186fae724fd1ba254` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/tokens.txt` |
| `model.json` | `4,044` | `5e3a9e0a4844cd766e5494948716eea51bfeaaf4aeeb7befc33bcc0bbad20fec` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/model.json` |

## 2. `kanaria-v1.0-fp32`（オプション高精度モデル・合計 `1,005.20 MiB` / `1,054,033,469 B`）

- **リポジトリ**: `Parakeet-Inc/kanaria`
- **固定コミット SHA**: `fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d`
- **ライセンス**: Apache-2.0

| ファイル名 | サイズ (Bytes) | SHA-256 | ダウンロード URL |
| :--- | ---: | :--- | :--- |
| `encoder.onnx` | `1,031,438,346` | `423067bc6402049ef88d61e3131940fc4024e103fd23491db249660bda2d5364` | `https://huggingface.co/Parakeet-Inc/kanaria/resolve/fcacf1edea2ba8d3446a0bf5968a8c6e721dca7d/onnx/v1_0/encoder.onnx` |
| `decoder.onnx` | `11,796,276` | `c707b1ec5a984187731492ffe7fdcf71d07c3100d00994df95407dd0814b456b` | （`kanaria-v1.0-int8` と同一） |
| `joiner.onnx` | `10,748,942` | `d5adbd7cc44de800307c89b55dfc3f6aa7888b071c553e367618c563d5f9071e` | （`kanaria-v1.0-int8` と同一） |
| `tokens.txt` | `45,861` | `591d1ef10411dda0bda1d01c3d7f17d3e6b9bdf4127b617186fae724fd1ba254` | （`kanaria-v1.0-int8` と同一） |
| `model.json` | `4,044` | `5e3a9e0a4844cd766e5494948716eea51bfeaaf4aeeb7befc33bcc0bbad20fec` | （`kanaria-v1.0-int8` と同一） |

## 3. `silero-vad-v6.3`（発話区間検出モデル・合計 `2.10 MiB` / `2,204,103 B`）

- **リポジトリ**: `snakers4/silero-vad`
- **固定コミット SHA**: `63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01`
- **ライセンス**: MIT

| ファイル名 | サイズ (Bytes) | SHA-256 | ダウンロード URL |
| :--- | ---: | :--- | :--- |
| `silero_vad.onnx` | `2,204,103` | `f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31` | `https://raw.githubusercontent.com/snakers4/silero-vad/63d4a2a7bfce8cd9bb39ed8fa0afcb5236d73e01/src/silero_vad/data/silero_vad.onnx` |

## 4. オフライン / エアギャップ環境向け事前キャッシュ配置手順

キャッシュルートは `AIAGENT_ASR_MODEL_CACHE_DIR`（既定: `${XDG_CACHE_HOME:-~/.cache}/aiagent_multimodal/asr`、Docker 環境: `/var/lib/aiagent/asr-models`）で指定する。

### 4.1 ディレクトリレイアウト

```text
<AIAGENT_ASR_MODEL_CACHE_DIR>/
├── kanaria-v1.0-int8/
│   ├── encoder.q8.onnx
│   ├── decoder.onnx
│   ├── joiner.onnx
│   ├── tokens.txt
│   └── model.json
└── silero-vad-v6.3/
    └── silero_vad.onnx
```

### 4.2 事前配置および検証手順

1. 外部接続可能な端末で上記 URL から全ファイルを取得し、`sha256sum` で表記載の全ハッシュ値と一致することを確認する。
2. エアギャップ環境の `<AIAGENT_ASR_MODEL_CACHE_DIR>` 配下に上記レイアウトでコピーする（Docker ボリューム運用時は `UID 10001:GID 10001` 読取権限を付与）。
3. 環境変数 `AIAGENT_ASR_OFFLINE_MODE=true` および `AIAGENT_ASR_AUTO_UPDATE=false` を設定して起動する。
4. `AsrModelManager.verify_model("kanaria-v1.0-int8", check_hashes=True)` または `GET /v1/asr/models` で全モデルが `installed: true` であることを確認する。未配置・改ざん時は外部通信を一切行わず `OFFLINE_MODEL_MISSING` を返却する。
