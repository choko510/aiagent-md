//! Lightweight Markdown block parser for realistic message rendering & height estimation.

#[derive(Debug, Clone, PartialEq, Eq)]
pub enum MdBlock<'a> {
    Heading { level: u8, text: &'a str },
    Paragraph(&'a str),
    Bullet(&'a str),
    CodeBlock { lang: &'a str, code: String },
    Table { headers: Vec<&'a str>, rows: Vec<Vec<&'a str>> },
}

pub fn parse_markdown_blocks(input: &str) -> Vec<MdBlock<'_>> {
    let mut blocks = Vec::new();
    let lines: Vec<&str> = input.lines().collect();
    let mut i = 0;

    while i < lines.len() {
        let line = lines[i];
        let trimmed = line.trim();

        if trimmed.is_empty() {
            i += 1;
            continue;
        }

        // Fenced code block
        if let Some(rest) = trimmed.strip_prefix("```") {
            let lang = rest.trim();
            i += 1;
            let mut code_lines = Vec::new();
            while i < lines.len() {
                if lines[i].trim().starts_with("```") {
                    i += 1;
                    break;
                }
                code_lines.push(lines[i]);
                i += 1;
            }
            blocks.push(MdBlock::CodeBlock {
                lang,
                code: code_lines.join("\n"),
            });
            continue;
        }

        // Heading
        if trimmed.starts_with('#') {
            let level = trimmed.bytes().take_while(|&b| b == b'#').count().min(4) as u8;
            let text = trimmed[level as usize..].trim();
            if !text.is_empty() {
                blocks.push(MdBlock::Heading { level, text });
                i += 1;
                continue;
            }
        }

        // Markdown Table (header | sep | rows)
        if trimmed.starts_with('|')
            && i + 1 < lines.len()
            && is_table_separator(lines[i + 1].trim())
        {
            let headers = split_table_row(trimmed);
            i += 2;
            let mut rows = Vec::new();
            while i < lines.len() && lines[i].trim().starts_with('|') {
                rows.push(split_table_row(lines[i].trim()));
                i += 1;
            }
            blocks.push(MdBlock::Table { headers, rows });
            continue;
        }

        // Bullet list item
        if let Some(item) = trimmed
            .strip_prefix("- ")
            .or_else(|| trimmed.strip_prefix("・"))
            .or_else(|| trimmed.strip_prefix("* "))
        {
            blocks.push(MdBlock::Bullet(item.trim()));
            i += 1;
            continue;
        }

        // Paragraph: collect contiguous normal lines
        let start = i;
        while i < lines.len() {
            let t = lines[i].trim();
            if t.is_empty()
                || t.starts_with("```")
                || t.starts_with('#')
                || t.starts_with("- ")
                || t.starts_with("・")
                || t.starts_with("* ")
                || (t.starts_with('|')
                    && i + 1 < lines.len()
                    && is_table_separator(lines[i + 1].trim()))
            {
                break;
            }
            i += 1;
        }
        // Slice original input cleanly? Joining slices can't borrow &'a str if >1 line;
        // emit one Paragraph per line or slice via byte offsets when contiguous.
        for line in &lines[start..i] {
            blocks.push(MdBlock::Paragraph(line));
        }
    }

    blocks
}

fn is_table_separator(line: &str) -> bool {
    line.starts_with('|')
        && line.contains('-')
        && line
            .chars()
            .all(|c| matches!(c, '|' | '-' | ':' | ' '))
}

fn split_table_row(line: &str) -> Vec<&str> {
    let trimmed = line.trim().trim_matches('|');
    trimmed.split('|').map(|c| c.trim()).collect()
}
