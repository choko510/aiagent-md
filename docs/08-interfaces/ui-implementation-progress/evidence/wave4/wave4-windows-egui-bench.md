# Wave 4 実測ベンチマーク報告 — `client-app-desktop` (`egui` + `glow`, Windows x64)

- **測定日時**: `2026-12-07` (`2026-12-07T03:48:54Z`)
- **対象ブランチ**: `feat/ui4-a-windows-packaging`
- **対象バイナリ**: `client-ui-rs/target/release/client-app-desktop.exe` (`eframe 0.38.0` / `egui 0.38.0`, **`glow` バックエンド専用**。`wgpu` は Wave 0 実測未達のため除外)
- **位置付け**: **`EXPERIMENTAL (Windows Native Preview)`**（読み取り専用プロジェクション・非バイパス構成。承認・書込・認証更新は Trusted Web UI を正本とし、Rust ネイティブクライアントは任意・実験枠）
- **Raw JSON 証跡**: [bench_windows_wave4.json](bench_windows_wave4.json)
- **計測ハーネス**: `ui-experiments/wave4-windows-bench/bench_windows_wave4.py`

## 1. 測定環境・パッケージング諸元

| 項目 | 実測値 / 状態 |
|---|---|
| OS / Arch | `Windows-11-10.0.26320-SP0` (`AMD64`, Logical CPUs: `16`, RAM: `31,831 MB`) |
| Toolchain | `rustc 1.99.1 (58cf8f9c3 2026-10-13)`, Python `3.14.3` |
| CJK / Mono フォント | `C:\Windows\Fonts\NotoSansJP-VF.ttf`, `C:\Windows\Fonts\consola.ttf` |
| **P11: バイナリサイズ** | **`8,846,848` bytes (`8.847 MB` / `8.437 MiB`)** |
| Portable Bundle (`package-windows.ps1`) | `client-app-desktop.exe`, `README-EXPERIMENTAL.txt`, `SHA256SUMS.txt`, `SBOM.json` (`cargo metadata --format-version 1`) |
| Authenticode 署名 | `PARKED_EXTERNAL (no code-signing certificate configured)` |

## 2. 5試行実測サマリー（P01–P06, P11）

> **統計注記**: P02 起動時間は各 `N = 5`（`< 100`）のため **p95 は未算出** とし、5試行の median / min–max / raw 値を報告する。

| 指標 ID | 計測内容 | 5試行 median (min–max) | Raw 5試行 |
|---|---|---|---|
| **P01 (RAM)** | Idle 100件メッセージ `idle_ram_uss_mib` | **57.629 MiB** (57.512–58.016) | `[57.641, 58.016, 57.629, 57.512, 57.578]` |
| **P01 (Commit)** | Idle 100件 Private Commit [MiB] | **120.797 MiB** (119.492–121.324) | `[121.324, 120.797, 120.453, 119.492, 120.812]` |
| **P01 (CPU)** | Idle CPU (`idle_cpu_pct` System / 1-Core) | **0.000%** (0.000–0.000) | `[0.0, 0.0, 0.0, 0.0, 0.0]` |
| **P02 (Cold)** | 外部プロセス起動〜初回描画後終了 (`cold_start_ms`) | **297.447 ms** (284.616–3289.705) | `[3289.705, 300.819, 284.616, 293.668, 297.447]` |
| **P02 (First Paint)** | `main()`〜初回フレーム完了 (`first_paint_ms`) | **170.205 ms** (162.626–175.103) | `[175.103, 170.205, 162.626, 171.103, 165.234]` |
| **P03/P05/P06 (Scroll)** | 10,000件仮想スクロール frame interval p95 (`scroll_10k_p95_ms`, 150 frames) | **17.076 ms** (16.903–17.345) | `[16.903, 17.014, 17.14, 17.076, 17.345]` |
| **P03/P05/P06 (UI CPU)** | 10,000件 `ui()` CPU 処理時間 p95 [ms] | **1.052 ms** (0.977–1.110) | `[1.11, 1.052, 1.019, 1.107, 0.977]` |
| **P03/P05/P06 (Warmup Max)** | 10,000件初回ウォームアップ最大フレーム間隔 [ms] | **82.661 ms** (79.671–92.535) | `[89.894, 92.535, 82.661, 79.671, 80.571]` |
| **P11 (Binary)** | Release `.exe` サイズ (`binary_size_mb`) | **8.847 MB** (`8.437 MiB`) | `8,846,848` bytes |

- **仮想化・アンカー検証**: 10,000件可変長メッセージ中、同時描画アイテム上限は **14件**、スクロールアンカー保持は **5/5 試行 `true`**。
- **Safe-Start 確認**: P02 全試行で `safe_start_source = "builtin_safe_start"` 起動と日本語/等幅フォントロードを確認。

## 3. セキュリティ境界と制限事項

1. **Read-Only / Non-Bypass**: `client-transport` は純粋 Rust `std::net::TcpStream` による HTTP/1.1 `GET` + bounded SSE（キュー上限 `<= 32`、`revocationEpoch` フェンス）のみを実装し、ローカル DB 直接参照・シェル実行・承認バイパスを持たない。
2. **Trusted Shell Bar**: `ProtectedShellInvariants::builtin_default()` により `EXPERIMENTAL (Windows Native Preview)` バッジ・Read-Only 注意表示・Auth / Emergency Stop をテーマ上書き不可で描画する。
3. **外部ゲート (`PARKED_EXTERNAL`)**: Windows Authenticode 署名証明書が未設定のため署名は未実施（`SHA256SUMS.txt` と `SBOM.json` を同梱）。また HTTPS 直接接続は未実装（ローカル HTTP / TLS リバースプロキシ経由を前提）。
