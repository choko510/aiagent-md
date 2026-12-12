use serde::{Deserialize, Serialize};
use std::borrow::Cow;
use std::fmt;

/// Column alignment for Markdown tables.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TableAlignment {
    Left,
    Center,
    Right,
}

/// Safe, data-only inline Markdown AST node.
///
/// Raw HTML and executable scripts are never represented as executable markup;
/// any raw HTML tags remain inert plain text in [`MarkdownInline::Text`].
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum MarkdownInline {
    Text { text: String },
    Bold { children: Vec<MarkdownInline> },
    Italic { children: Vec<MarkdownInline> },
    Code { code: String },
    Link { label: String, url: String },
}

/// Safe, data-only block Markdown AST node.
#[derive(Debug, Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
pub enum MarkdownBlock {
    Heading {
        level: u8,
        inlines: Vec<MarkdownInline>,
    },
    Paragraph {
        inlines: Vec<MarkdownInline>,
    },
    CodeBlock {
        language: Option<String>,
        code: String,
    },
    BulletList {
        items: Vec<Vec<MarkdownInline>>,
    },
    OrderedList {
        start: u32,
        items: Vec<Vec<MarkdownInline>>,
    },
    Table {
        headers: Vec<Vec<MarkdownInline>>,
        alignments: Vec<TableAlignment>,
        rows: Vec<Vec<Vec<MarkdownInline>>>,
    },
    Blockquote {
        blocks: Vec<MarkdownBlock>,
    },
    ThematicBreak,
}

/// Validates that a link URL uses strictly `http://` or `https://` and contains
/// no ASCII control characters or whitespace smuggling.
///
/// Rejects `javascript:`, `data:`, `vbscript:`, `file:`, `blob:`, protocol-relative
/// `//`, and any other scheme.
pub fn sanitize_markdown_url(raw: &str) -> Option<String> {
    let trimmed = raw.trim();
    if trimmed.is_empty() {
        return None;
    }
    // Reject any control chars (NUL, tabs, CR, LF) that browsers might strip to smuggle `javascript:`
    if trimmed.chars().any(|c| c.is_control() || c.is_whitespace()) {
        return None;
    }
    let bytes = trimmed.as_bytes();
    let rest = if bytes.len() >= 8 && bytes[..8].eq_ignore_ascii_case(b"https://") {
        &trimmed[8..]
    } else if bytes.len() >= 7 && bytes[..7].eq_ignore_ascii_case(b"http://") {
        &trimmed[7..]
    } else {
        return None;
    };
    // Must have a non-empty authority after scheme
    if rest.is_empty() || rest.starts_with('/') {
        return None;
    }
    Some(trimmed.to_string())
}

/// Zero-allocation [`fmt::Display`] wrapper that writes HTML-escaped text directly
/// into the destination formatter (e.g. `write!(out, "{}", HtmlEscaped(text))`).
#[derive(Debug, Clone, Copy)]
pub struct HtmlEscaped<'a>(pub &'a str);

impl fmt::Display for HtmlEscaped<'_> {
    fn fmt(&self, f: &mut fmt::Formatter<'_>) -> fmt::Result {
        let bytes = self.0.as_bytes();
        let mut last = 0;
        for (i, &b) in bytes.iter().enumerate() {
            let esc = match b {
                b'&' => "&amp;",
                b'<' => "&lt;",
                b'>' => "&gt;",
                b'"' => "&quot;",
                b'\'' => "&#39;",
                _ => continue,
            };
            if last < i {
                f.write_str(&self.0[last..i])?;
            }
            f.write_str(esc)?;
            last = i + 1;
        }
        if last < bytes.len() {
            f.write_str(&self.0[last..])?;
        }
        Ok(())
    }
}

/// Appends HTML-escaped text directly into `out` without allocating an intermediate `String`.
pub fn write_escaped_html(out: &mut String, input: &str) {
    let bytes = input.as_bytes();
    let mut last = 0;
    for (i, &b) in bytes.iter().enumerate() {
        let esc = match b {
            b'&' => "&amp;",
            b'<' => "&lt;",
            b'>' => "&gt;",
            b'"' => "&quot;",
            b'\'' => "&#39;",
            _ => continue,
        };
        if last < i {
            out.push_str(&input[last..i]);
        }
        out.push_str(esc);
        last = i + 1;
    }
    if last < bytes.len() {
        out.push_str(&input[last..]);
    }
}

/// Escapes HTML metacharacters for DOM renderers converting plain text nodes.
pub fn escape_html(input: &str) -> String {
    if !input
        .bytes()
        .any(|b| matches!(b, b'&' | b'<' | b'>' | b'"' | b'\''))
    {
        return input.to_owned();
    }
    let mut out = String::with_capacity(input.len() + 8);
    write_escaped_html(&mut out, input);
    out
}

/// Flattens parsed inline nodes into plain text (for accessible labels and previews).
pub fn inlines_to_plain_text(inlines: &[MarkdownInline]) -> String {
    let mut out = String::new();
    push_inlines_plain_text(inlines, &mut out);
    out
}

fn push_inlines_plain_text(inlines: &[MarkdownInline], out: &mut String) {
    for node in inlines {
        match node {
            MarkdownInline::Text { text } => out.push_str(text),
            MarkdownInline::Bold { children } | MarkdownInline::Italic { children } => {
                push_inlines_plain_text(children, out);
            }
            MarkdownInline::Code { code } => out.push_str(code),
            MarkdownInline::Link { label, .. } => out.push_str(label),
        }
    }
}

/// Parses Markdown text into a safe, data-only AST of [`MarkdownBlock`]s.
///
/// - Raw HTML/JS tags are never parsed as HTML and remain inert plain text.
/// - Links are restricted to `http://` and `https://` via [`sanitize_markdown_url`].
pub fn parse_markdown(input: &str) -> Vec<MarkdownBlock> {
    let normalized: Cow<'_, str> = if input.as_bytes().contains(&b'\r') {
        Cow::Owned(input.replace("\r\n", "\n").replace('\r', "\n"))
    } else {
        Cow::Borrowed(input)
    };
    let lines: Vec<&str> = normalized.lines().collect();
    parse_blocks(&lines, 0)
}

const MAX_QUOTE_DEPTH: usize = 8;

fn parse_blocks(lines: &[&str], depth: usize) -> Vec<MarkdownBlock> {
    let mut blocks = Vec::new();
    let mut i = 0;

    while i < lines.len() {
        let line = lines[i];
        let trimmed = line.trim();

        if trimmed.is_empty() {
            i += 1;
            continue;
        }

        // 1. Fenced code block (``` or ~~~)
        if let Some((fence_char, fence_len, lang)) = parse_fence_open(trimmed) {
            i += 1;
            let start_idx = i;
            let mut end_idx = lines.len();
            while i < lines.len() {
                let candidate = lines[i].trim();
                if is_fence_close(candidate, fence_char, fence_len) {
                    end_idx = i;
                    i += 1;
                    break;
                }
                i += 1;
            }
            blocks.push(MarkdownBlock::CodeBlock {
                language: lang,
                code: lines[start_idx..end_idx].join("\n"),
            });
            continue;
        }

        // 2. ATX Heading (# .. ######)
        if let Some((level, content)) = parse_heading(trimmed) {
            blocks.push(MarkdownBlock::Heading {
                level,
                inlines: parse_inlines(content),
            });
            i += 1;
            continue;
        }

        // 3. Thematic break (---, ***, ___)
        if is_thematic_break(trimmed) {
            blocks.push(MarkdownBlock::ThematicBreak);
            i += 1;
            continue;
        }

        // 4. Blockquote (> ...)
        if trimmed.starts_with('>') && depth < MAX_QUOTE_DEPTH {
            let mut quote_lines = Vec::new();
            while i < lines.len() {
                let t = lines[i].trim_start();
                if let Some(rest) = t.strip_prefix('>') {
                    quote_lines.push(rest.strip_prefix(' ').unwrap_or(rest));
                    i += 1;
                } else {
                    break;
                }
            }
            let inner = parse_blocks(&quote_lines, depth + 1);
            blocks.push(MarkdownBlock::Blockquote { blocks: inner });
            continue;
        }

        // 5. Pipe table (header row + separator row)
        if i + 1 < lines.len()
            && looks_like_table_row(trimmed)
            && let Some(alignments) = parse_table_separator(lines[i + 1].trim())
        {
            let header_cells = split_table_row(trimmed);
            if header_cells.len() == alignments.len() && !alignments.is_empty() {
                let headers = header_cells
                    .into_iter()
                    .map(|c| parse_inlines(c.trim()))
                    .collect();
                i += 2;
                let mut rows = Vec::new();
                while i < lines.len() {
                    let row_trimmed = lines[i].trim();
                    if row_trimmed.is_empty() || !looks_like_table_row(row_trimmed) {
                        break;
                    }
                    let mut cells = split_table_row(row_trimmed);
                    cells.resize(alignments.len(), "");
                    let parsed_row = cells
                        .into_iter()
                        .take(alignments.len())
                        .map(|c| parse_inlines(c.trim()))
                        .collect();
                    rows.push(parsed_row);
                    i += 1;
                }
                blocks.push(MarkdownBlock::Table {
                    headers,
                    alignments,
                    rows,
                });
                continue;
            }
        }

        // 6. Bullet list (-, *, +)
        if parse_bullet_item(trimmed).is_some() {
            let mut items = Vec::new();
            while i < lines.len() {
                if let Some(item_text) = parse_bullet_item(lines[i].trim()) {
                    items.push(parse_inlines(item_text));
                    i += 1;
                } else {
                    break;
                }
            }
            blocks.push(MarkdownBlock::BulletList { items });
            continue;
        }

        // 7. Ordered list (1. ...)
        if let Some((start_num, _)) = parse_ordered_item(trimmed) {
            let mut items = Vec::new();
            while i < lines.len() {
                if let Some((_, item_text)) = parse_ordered_item(lines[i].trim()) {
                    items.push(parse_inlines(item_text));
                    i += 1;
                } else {
                    break;
                }
            }
            blocks.push(MarkdownBlock::OrderedList {
                start: start_num,
                items,
            });
            continue;
        }

        // 8. Paragraph (collect contiguous plain lines)
        let start_para = i;
        while i < lines.len() {
            let cur = lines[i].trim();
            if cur.is_empty()
                || parse_fence_open(cur).is_some()
                || parse_heading(cur).is_some()
                || is_thematic_break(cur)
                || cur.starts_with('>')
                || parse_bullet_item(cur).is_some()
                || parse_ordered_item(cur).is_some()
                || (i + 1 < lines.len()
                    && looks_like_table_row(cur)
                    && parse_table_separator(lines[i + 1].trim()).is_some())
            {
                break;
            }
            i += 1;
        }
        if i > start_para {
            if i == start_para + 1 {
                blocks.push(MarkdownBlock::Paragraph {
                    inlines: parse_inlines(lines[start_para].trim()),
                });
            } else {
                let mut joined = String::with_capacity(
                    lines[start_para..i]
                        .iter()
                        .map(|l| l.trim().len() + 1)
                        .sum(),
                );
                for (offset, l) in lines[start_para..i].iter().enumerate() {
                    if offset > 0 {
                        joined.push(' ');
                    }
                    joined.push_str(l.trim());
                }
                blocks.push(MarkdownBlock::Paragraph {
                    inlines: parse_inlines(&joined),
                });
            }
        } else {
            // Safety fallback to guarantee forward progress
            blocks.push(MarkdownBlock::Paragraph {
                inlines: parse_inlines(trimmed),
            });
            i += 1;
        }
    }

    blocks
}

fn parse_fence_open(trimmed: &str) -> Option<(char, usize, Option<String>)> {
    let first_byte = *trimmed.as_bytes().first()?;
    if first_byte != b'`' && first_byte != b'~' {
        return None;
    }
    let first = first_byte as char;
    let count = trimmed.bytes().take_while(|&b| b == first_byte).count();
    if count < 3 {
        return None;
    }
    let rest = trimmed[count..].trim();
    // Backtick info strings cannot contain backticks
    if first == '`' && rest.as_bytes().contains(&b'`') {
        return None;
    }
    let lang = if rest.is_empty() {
        None
    } else {
        // Keep only safe identifier characters for syntax highlighter hints
        let clean: String = rest
            .split_whitespace()
            .next()
            .unwrap_or("")
            .chars()
            .filter(|c| c.is_ascii_alphanumeric() || matches!(c, '-' | '_' | '+' | '#'))
            .take(32)
            .collect();
        if clean.is_empty() { None } else { Some(clean) }
    };
    Some((first, count, lang))
}

fn is_fence_close(trimmed: &str, fence_char: char, min_len: usize) -> bool {
    let fb = fence_char as u8;
    let count = trimmed.bytes().take_while(|&b| b == fb).count();
    count >= min_len && trimmed[count..].trim().is_empty()
}

fn parse_heading(trimmed: &str) -> Option<(u8, &str)> {
    let hashes = trimmed.bytes().take_while(|&b| b == b'#').count();
    if !(1..=6).contains(&hashes) {
        return None;
    }
    let rest = &trimmed[hashes..];
    if !rest.is_empty() && !rest.starts_with(' ') {
        return None;
    }
    let content = rest.trim().trim_end_matches('#').trim();
    Some((hashes as u8, content))
}

fn is_thematic_break(trimmed: &str) -> bool {
    let mut marker: Option<u8> = None;
    let mut count = 0usize;
    for ch in trimmed.chars() {
        if ch.is_whitespace() {
            continue;
        }
        let b = match ch {
            '-' => b'-',
            '*' => b'*',
            '_' => b'_',
            _ => return false,
        };
        match marker {
            None => {
                marker = Some(b);
                count = 1;
            }
            Some(m) if m == b => count += 1,
            Some(_) => return false,
        }
    }
    count >= 3
}

fn parse_bullet_item(trimmed: &str) -> Option<&str> {
    let first = *trimmed.as_bytes().first()?;
    if !matches!(first, b'-' | b'*' | b'+') {
        return None;
    }
    let rest = &trimmed[1..];
    rest.strip_prefix(' ').map(str::trim_start)
}

fn parse_ordered_item(trimmed: &str) -> Option<(u32, &str)> {
    let digits_len = trimmed.bytes().take_while(u8::is_ascii_digit).count();
    if digits_len == 0 || digits_len > 9 {
        return None;
    }
    let rest = &trimmed[digits_len..];
    let after_delim = rest
        .strip_prefix(". ")
        .or_else(|| rest.strip_prefix(") "))?;
    let num = trimmed[..digits_len].parse::<u32>().ok()?;
    Some((num, after_delim.trim_start()))
}

fn looks_like_table_row(trimmed: &str) -> bool {
    trimmed.as_bytes().contains(&b'|')
}

fn split_table_row(trimmed: &str) -> Vec<&str> {
    let stripped_prefix = trimmed.strip_prefix('|').unwrap_or(trimmed);
    let inner = stripped_prefix.strip_suffix('|').unwrap_or(stripped_prefix);
    inner.split('|').map(str::trim).collect()
}

fn parse_table_separator(trimmed: &str) -> Option<Vec<TableAlignment>> {
    if !trimmed.as_bytes().contains(&b'|') && !trimmed.as_bytes().contains(&b'-') {
        return None;
    }
    let cells = split_table_row(trimmed);
    if cells.is_empty() {
        return None;
    }
    let mut alignments = Vec::with_capacity(cells.len());
    for cell in cells {
        let c = cell.trim();
        if c.len() < 3 {
            return None;
        }
        let left_colon = c.starts_with(':');
        let right_colon = c.ends_with(':');
        let core = c.trim_start_matches(':').trim_end_matches(':');
        if core.len() < 3 || !core.bytes().all(|b| b == b'-') {
            return None;
        }
        let align = match (left_colon, right_colon) {
            (true, true) => TableAlignment::Center,
            (false, true) => TableAlignment::Right,
            _ => TableAlignment::Left,
        };
        alignments.push(align);
    }
    Some(alignments)
}

/// Parses inline Markdown syntax into safe [`MarkdownInline`] nodes.
pub fn parse_inlines(input: &str) -> Vec<MarkdownInline> {
    if input.is_empty() {
        return Vec::new();
    }
    let bytes = input.as_bytes();
    // Fast path: plain text with no inline syntax delimiters allocates exactly once.
    if !bytes
        .iter()
        .any(|&b| matches!(b, b'`' | b'[' | b'*' | b'_'))
    {
        return vec![MarkdownInline::Text {
            text: input.to_owned(),
        }];
    }

    let mut out = Vec::with_capacity(4);
    let mut buf = String::new();
    let len = bytes.len();
    let mut i = 0;

    while i < len {
        // Inline code: `...`
        if bytes[i] == b'`'
            && let Some(end_rel) = input[i + 1..].find('`')
        {
            flush_text(&mut buf, &mut out);
            let code = &input[i + 1..i + 1 + end_rel];
            out.push(MarkdownInline::Code {
                code: code.to_owned(),
            });
            i += 2 + end_rel;
            continue;
        }

        // Link: [label](url) — strictly sanitized to http:// or https://
        if bytes[i] == b'['
            && let Some((label, url, consumed)) = parse_link_at(&input[i..])
        {
            flush_text(&mut buf, &mut out);
            if let Some(safe_url) = sanitize_markdown_url(url) {
                out.push(MarkdownInline::Link {
                    label: label.to_owned(),
                    url: safe_url,
                });
            } else {
                // Unsafe scheme (javascript:, data:, etc.) downgraded to inert plain text
                out.push(MarkdownInline::Text {
                    text: label.to_owned(),
                });
            }
            i += consumed;
            continue;
        }

        // Bold: **...** or __...__
        if i + 1 < len
            && ((bytes[i] == b'*' && bytes[i + 1] == b'*')
                || (bytes[i] == b'_' && bytes[i + 1] == b'_'))
        {
            let delim = &input[i..i + 2];
            if let Some(end_rel) = input[i + 2..].find(delim)
                && end_rel > 0
            {
                flush_text(&mut buf, &mut out);
                let inner = &input[i + 2..i + 2 + end_rel];
                out.push(MarkdownInline::Bold {
                    children: parse_inlines(inner),
                });
                i += 4 + end_rel;
                continue;
            }
        }

        // Italic: *...* or _..._
        if bytes[i] == b'*' || bytes[i] == b'_' {
            let delim = bytes[i] as char;
            // Avoid triggering italic on mid-word underscores like `foo_bar_baz`
            let prev_is_alnum = i > 0
                && input[..i]
                    .chars()
                    .next_back()
                    .is_some_and(|c| c.is_alphanumeric());
            if !(delim == '_' && prev_is_alnum)
                && let Some(end_rel) = input[i + 1..].find(delim)
                && end_rel > 0
            {
                let inner = &input[i + 1..i + 1 + end_rel];
                if !inner.starts_with(' ') && !inner.ends_with(' ') {
                    flush_text(&mut buf, &mut out);
                    out.push(MarkdownInline::Italic {
                        children: parse_inlines(inner),
                    });
                    i += 2 + end_rel;
                    continue;
                }
            }
        }

        // Batch contiguous non-delimiter bytes to minimize push/reallocation overhead
        let text_start = i;
        let ch = input[i..].chars().next().unwrap();
        i += ch.len_utf8();
        while i < len && !matches!(bytes[i], b'`' | b'[' | b'*' | b'_') {
            i += 1;
        }
        buf.push_str(&input[text_start..i]);
    }

    flush_text(&mut buf, &mut out);
    out
}

fn flush_text(buf: &mut String, out: &mut Vec<MarkdownInline>) {
    if !buf.is_empty() {
        out.push(MarkdownInline::Text {
            text: std::mem::take(buf),
        });
    }
}

fn parse_link_at(slice: &str) -> Option<(&str, &str, usize)> {
    // Expect `[label](url)`
    let rest = slice.strip_prefix('[')?;
    let close_bracket = rest.find(']')?;
    let label = &rest[..close_bracket];
    let after_bracket = &rest[close_bracket + 1..];
    let after_paren = after_bracket.strip_prefix('(')?;
    let close_paren = after_paren.find(')')?;
    let url = &after_paren[..close_paren];
    let consumed = 1 + close_bracket + 2 + close_paren + 1;
    Some((label, url, consumed))
}

#[cfg(test)]
mod regression_tests {
    use super::*;

    fn reference_escape_html(input: &str) -> String {
        let mut out = String::with_capacity(input.len());
        for ch in input.chars() {
            match ch {
                '&' => out.push_str("&amp;"),
                '<' => out.push_str("&lt;"),
                '>' => out.push_str("&gt;"),
                '"' => out.push_str("&quot;"),
                '\'' => out.push_str("&#39;"),
                _ => out.push(ch),
            }
        }
        out
    }

    #[test]
    fn html_escaping_matches_reference_implementation() {
        let samples = [
            "",
            "plain ascii text",
            "<script>alert(\"xss\" & '1')</script>",
            "日本語 & <タグ> \"引用\" '単引用' 🚀",
            "&&<<>>\"\"''",
        ];
        for s in samples {
            let expected = reference_escape_html(s);
            assert_eq!(escape_html(s), expected);
            assert_eq!(format!("{}", HtmlEscaped(s)), expected);
        }
    }

    #[test]
    fn markdown_handles_japanese_unicode_crlf_tables_links_unsafe_urls_and_fences() {
        let input = "# 日本語見出し 🚀\r\n\r\n本文に **太字** と *斜体* と `コード` と [安全](https://example.com/a?x=1&y=2) と [危険](JaVaScRiPt:alert(1)) と [データ](data:text/html,hi)。\r\n\r\n| 項目 | 値 |\r\n| :--- | ---: |\r\n| 温度 | 300K |\r\n| 都市 | İstanbul |\r\n\r\n---\r\n\r\n```rust\r\nlet x = \"<tag>&'\";\r\n```\r\n";
        let blocks = parse_markdown(input);
        assert_eq!(blocks.len(), 5);

        match &blocks[0] {
            MarkdownBlock::Heading { level: 1, inlines } => {
                assert_eq!(inlines_to_plain_text(inlines), "日本語見出し 🚀");
            }
            other => panic!("expected Heading, got {other:?}"),
        }

        match &blocks[1] {
            MarkdownBlock::Paragraph { inlines } => {
                assert!(inlines.iter().any(|n| matches!(
                    n,
                    MarkdownInline::Bold { children } if inlines_to_plain_text(children) == "太字"
                )));
                assert!(inlines.iter().any(|n| matches!(
                    n,
                    MarkdownInline::Italic { children } if inlines_to_plain_text(children) == "斜体"
                )));
                assert!(inlines.iter().any(|n| matches!(
                    n,
                    MarkdownInline::Code { code } if code == "コード"
                )));
                assert!(inlines.iter().any(|n| matches!(
                    n,
                    MarkdownInline::Link { label, url }
                        if label == "安全" && url == "https://example.com/a?x=1&y=2"
                )));
                assert!(!inlines.iter().any(|n| matches!(
                    n,
                    MarkdownInline::Link { url, .. }
                        if url.to_ascii_lowercase().starts_with("javascript:")
                            || url.to_ascii_lowercase().starts_with("data:")
                )));
            }
            other => panic!("expected Paragraph, got {other:?}"),
        }

        match &blocks[2] {
            MarkdownBlock::Table { headers, rows, .. } => {
                let hdr: Vec<String> = headers.iter().map(|h| inlines_to_plain_text(h)).collect();
                assert_eq!(hdr, vec!["項目", "値"]);
                assert_eq!(rows.len(), 2);
                assert_eq!(inlines_to_plain_text(&rows[0][1]), "300K");
                assert_eq!(inlines_to_plain_text(&rows[1][1]), "İstanbul");
            }
            other => panic!("expected Table, got {other:?}"),
        }

        assert!(matches!(blocks[3], MarkdownBlock::ThematicBreak));
        assert!(matches!(
            &blocks[4],
            MarkdownBlock::CodeBlock { language: Some(lang), code }
                if lang == "rust" && code.contains("<tag>&'")
        ));

        // Unsafe URL sanitizer checks (case-insensitive)
        assert_eq!(sanitize_markdown_url("JaVaScRiPt:alert(1)"), None);
        assert_eq!(sanitize_markdown_url("vbscript:msgbox(1)"), None);
        assert_eq!(sanitize_markdown_url("data:text/html,hi"), None);
        assert_eq!(sanitize_markdown_url("file:///etc/passwd"), None);
        assert_eq!(
            sanitize_markdown_url("https://example.com/ok"),
            Some("https://example.com/ok".to_string())
        );

        // LF equivalent must produce identical AST
        let lf_input = input.replace("\r\n", "\n");
        let lf_blocks = parse_markdown(&lf_input);
        assert_eq!(blocks, lf_blocks);
    }
}
