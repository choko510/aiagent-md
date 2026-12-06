# Wave 4 実測ベンチマーク報告 — `client-app-desktop` (`egui` + `glow`, Windows x64)

- **測定日時**: `2026-12-06` (`2026-12-06T17:22:03Z`)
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
| **P11: バイナリサイズ** | **`8,844,800` bytes (`8.845 MB` / `8.435 MiB`)** |
| Portable Bundle (`package-windows.ps1`) | `client-app-desktop.exe`, `README-EXPERIMENTAL.txt`, `SHA256SUMS.txt`, `SBOM.json` (`cargo metadata --format-version 1`) |
| Authenticode 署名 | `PARKED_EXTERNAL (no code-signing certificate configured)` |

## 2. 5試行実測サマリー（P01–P06, P11）

> **統計注記**: P02 起動時間は各 `N = 5`（`< 100`）のため **p95 は未算出** とし、5試行の median / min–max / raw 値を報告する。

| 指標 ID | 計測内容 | 5試行 median (min–max) | Raw 5試行 |
|---|---|---|---|
| **P01 (RAM)** | Idle 100件メッセージ `idle_ram_uss_mib` | **59.766 MiB** (59.340–59.984) | `[59.746, 59.984, 59.766, 59.34, 59.887]` |
| **P01 (Commit)** | Idle 100件 Private Commit [MiB] | **121.676 MiB** (120.926–122.121) | `[121.145, 122.035, 121.676, 120.926, 122.121]` |
| **P01 (CPU)** | Idle CPU (`idle_cpu_pct` System / 1-Core) | **0.000%** (0.000–0.000) | `[0.0, 0.0, 0.0, 0.0, 0.0]` |
| **P02 (Cold)** | 外部プロセス起動〜初回描画後終了 (`cold_start_ms`) | **299.848 ms** (297.657–313.094) | `[297.657, 313.094, 310.353, 299.551, 299.848]` |
| **P02 (First Paint)** | `main()`〜初回フレーム完了 (`first_paint_ms`) | **172.705 ms** (159.891–186.356) | `[159.891, 186.356, 172.705, 171.074, 179.187]` |
| **P03/P05/P06 (Scroll)** | 10,000件仮想スクロール frame interval p95 (`scroll_10k_p95_ms`, 150 frames) | **1.611 ms** (1.463–1.712) | `[1.611, 1.595, 1.667, 1.712, 1.463]` |
| **P03/P05/P06 (UI CPU)** | 10,000件 `ui()` CPU 処理時間 p95 [ms] | **0.993 ms** (0.916–1.123) | `[1.123, 1.007, 0.916, 0.989, 0.993]` |
| **P03/P05/P06 (Warmup Max)** | 10,000件初回ウォームアップ最大フレーム間隔 [ms] | **113.639 ms** (107.165–136.280) | `[113.432, 132.183, 136.28, 107.165, 113.639]` |
| **P11 (Binary)** | Release `.exe` サイズ (`binary_size_mb`) | **8.845 MB** (`8.435 MiB`) | `8,844,800` bytes |

- **仮想化・アンカー検証**: 10,000件可変長メッセージ中、同時描画アイテム上限は **14件**、スクロールアンカー保持は **5/5 試行 `true`**。
- **Safe-Start 確認**: P02 全試行で `safe_start_source = "builtin_safe_start"` 起動と日本語/等幅フォントロードを確認。

## 3. セキュリティ境界と制限事項

1. **Read-Only / Non-Bypass**: `client-transport` は純粋 Rust `std::net::TcpStream` による HTTP/1.1 `GET` + bounded SSE（キュー上限 `<= 32`、`revocationEpoch` フェンス）のみを実装し、ローカル DB 直接参照・シェル実行・承認バイパスを持たない。
2. **Trusted Shell Bar**: `ProtectedShellInvariants::builtin_default()` により `EXPERIMENTAL (Windows Native Preview)` バッジ・Read-Only 注意表示・Auth / Emergency Stop をテーマ上書き不可で描画する。
3. **外部ゲート (`PARKED_EXTERNAL`)**: Windows Authenticode 署名証明書が未設定のため署名は未実施（`SHA256SUMS.txt` と `SBOM.json` を同梱）。また HTTPS 直接接続は未実装（ローカル HTTP / TLS リバースプロキシ経由を前提）。
