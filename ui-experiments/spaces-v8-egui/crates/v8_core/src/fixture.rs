use crate::model::{AuthorRole, ChatMessage, simple_msg};

/// Generates deterministic variable-height messages (Japanese + English + Markdown
/// headings, code blocks, and tables) identical in structure to the React baseline.
pub fn generate_messages(count: usize) -> Vec<ChatMessage> {
    let mut out = Vec::with_capacity(count);
    for i in 0..count {
        let hour = 9 + ((i / 60) % 14);
        let min = i % 60;
        let time = format!("{hour:02}:{min:02}");
        let who = if i % 2 == 0 {
            AuthorRole::You
        } else {
            AuthorRole::Ai
        };
        let kind = i % 7;
        let text = match kind {
            0 => format!(
                "[{i:05}] スクロールアンカーと日本語IME入力の挙動を確認したいです。Check CJK wrapping and selection copy."
            ),
            1 => format!(
                "## 応答 #{i}: 仮想スクロールと高さキャッシュ\n\n現在 {count} 件の可変長メッセージを保持しています。\n- 表示範囲のみをレイアウトし、フレーム時間を 16.7ms 以内に抑えます。\n- Visible range virtualization keeps frame time bounded under 60Hz."
            ),
            2 => format!(
                "## Code Sample #{i}\n```rust\npub fn visible_range(offsets: &[f32], y: f32, h: f32) -> std::ops::Range<usize> {{\n    let start = offsets.partition_point(|&top| top < y).saturating_sub(1);\n    let end = offsets.partition_point(|&top| top < y + h);\n    start..end\n}}\n```\n上記のバイナリサーチで 10,000 件でも O(log N) で可視範囲を算出します。"
            ),
            3 => format!(
                "## Wave 0 実測項目 #{i}\n| Metric | Target | Notes |\n|---|---|---|\n| Private WS | 50-100 MiB | GUI process tree |\n| Frame p95 | <= 16.7 ms | 10k variable messages |\n| Queue cap | <= 32 | Coalesced 50 updates/s |\n日本語と英語が混在するテーブルセルの折り返しと高さ計測を確認します。"
            ),
            4 => format!(
                "[{i:05}] OK、次のステップとして Activity オーバーレイと右 4 タブパネル（スレッド・メモ・成果物・実行）の切替を確認しよう。"
            ),
            5 => format!(
                "## 長文レビュー #{i}: 信頼境界とローカル投影\nWave 0 の PoC では Backend 権限を変更せず、`MOCK_PROJECTION` として承認ダイアログと停止フローを表示します。\n\n1. AI 生成 UI は認証・承認・停止ボタンを上書きしない。\n2. ストリーミング更新は結合キュー（最大 32 件）を経由し、入力中の IME コンポジションを破壊しない。\n3. Idle 時はイベント駆動の `request_repaint` のみを使用し、CPU 使用率 1% 未満を維持する。\n\nThis preserves strict isolation while benchmarking real rendering throughput."
            ),
            _ => format!(
                "[{i:05}] メモ保存とチャンネル分岐のテストメッセージ #{i} — variable height line check (ショートメッセージ)."
            ),
        };
        out.push(simple_msg(&format!("fx-{i}"), who, &text, &time, None));
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generates_exact_counts_with_markdown_features() {
        let m100 = generate_messages(100);
        assert_eq!(m100.len(), 100);
        assert!(m100.iter().any(|m| m.text.contains("```rust")));
        assert!(m100.iter().any(|m| m.text.contains("| Metric |")));
        assert!(m100.iter().any(|m| m.text.contains("日本語")));

        let m10k = generate_messages(10_000);
        assert_eq!(m10k.len(), 10_000);
    }
}
