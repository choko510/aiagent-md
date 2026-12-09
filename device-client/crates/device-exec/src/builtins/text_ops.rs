//! Typed read-only text line operations (`SortLines` and `UniqueLines`).

use crate::encoding::{decode_bytes, is_binary_sample, resolve_encoding_mode, EncodingMode};
use crate::native::{
    NativeError, NativeExecContext, SortLinesRequest, TextLinesResponse, UniqueLinesRequest,
};
use std::cmp::Ordering;
use std::path::Path;

const MAX_TEXT_LINES: usize = 50_000;

fn leading_numeric_prefix(s: &str) -> f64 {
    let trimmed = s.trim_start();
    let mut end = 0usize;
    let bytes = trimmed.as_bytes();
    if end < bytes.len() && (bytes[end] == b'+' || bytes[end] == b'-') {
        end += 1;
    }
    let mut saw_digit = false;
    let mut saw_dot = false;
    while end < bytes.len() {
        let b = bytes[end];
        if b.is_ascii_digit() {
            saw_digit = true;
            end += 1;
        } else if b == b'.' && !saw_dot {
            saw_dot = true;
            end += 1;
        } else {
            break;
        }
    }
    if !saw_digit {
        return 0.0;
    }
    trimmed[..end].parse::<f64>().unwrap_or(0.0)
}

fn read_text_lines(
    ctx: &NativeExecContext<'_>,
    path_str: &str,
    encoding: Option<&str>,
) -> Result<(String, Vec<String>, bool), NativeError> {
    let verified = ctx.fence.resolve_existing(Path::new(path_str))?;
    let enc_mode = match encoding {
        Some(label) => resolve_encoding_mode(label).map_err(NativeError::UnsupportedOption)?,
        None => EncodingMode::Auto,
    };
    let cap = ctx.config.effective_max_output_bytes();
    let (bytes, truncated) = ctx
        .provider
        .read_file_bounded_cancellable(ctx.fence, &verified, cap, ctx.cancel)?;
    if is_binary_sample(&bytes) {
        return Err(NativeError::BinaryFile(
            ctx.fence.relative_display(&verified),
        ));
    }
    let decoded = decode_bytes(&bytes, enc_mode, None);
    let mut lines: Vec<String> = decoded.text.lines().map(str::to_owned).collect();
    let mut trunc = truncated;
    if lines.len() > MAX_TEXT_LINES {
        lines.truncate(MAX_TEXT_LINES);
        trunc = true;
    }
    Ok((ctx.fence.relative_display(&verified), lines, trunc))
}

pub fn execute_sort_lines(
    ctx: &NativeExecContext<'_>,
    req: &SortLinesRequest,
) -> Result<TextLinesResponse, NativeError> {
    ctx.check_abort()?;
    let (rel, mut lines, truncated) = read_text_lines(ctx, &req.path, req.encoding.as_deref())?;

    lines.sort_by(|a, b| {
        let ord = if req.numeric {
            leading_numeric_prefix(a)
                .total_cmp(&leading_numeric_prefix(b))
                .then_with(|| {
                    if req.case_insensitive {
                        a.to_lowercase().cmp(&b.to_lowercase())
                    } else {
                        a.cmp(b)
                    }
                })
        } else if req.case_insensitive {
            a.to_lowercase().cmp(&b.to_lowercase())
        } else {
            a.cmp(b)
        };
        if req.reverse {
            ord.reverse()
        } else {
            ord
        }
    });

    ctx.check_abort()?;
    if req.unique {
        if req.case_insensitive {
            lines.dedup_by(|a, b| a.to_lowercase() == b.to_lowercase());
        } else {
            lines.dedup();
        }
    }

    ctx.check_abort()?;
    Ok(TextLinesResponse {
        path: rel,
        lines,
        truncated,
    })
}

pub fn execute_unique_lines(
    ctx: &NativeExecContext<'_>,
    req: &UniqueLinesRequest,
) -> Result<TextLinesResponse, NativeError> {
    ctx.check_abort()?;
    if req.only_duplicates && req.only_unique {
        return Err(NativeError::InvalidInput(
            "ONLY_DUPLICATES_AND_ONLY_UNIQUE_CONFLICT".into(),
        ));
    }
    let (rel, lines, truncated) = read_text_lines(ctx, &req.path, req.encoding.as_deref())?;

    let mut groups: Vec<(String, usize)> = Vec::new();
    for line in lines {
        let same = groups.last().is_some_and(|(prev, _)| {
            if req.case_insensitive {
                prev.to_lowercase().cmp(&line.to_lowercase()) == Ordering::Equal
            } else {
                prev == &line
            }
        });
        if same {
            if let Some(last) = groups.last_mut() {
                last.1 += 1;
            }
        } else {
            groups.push((line, 1));
        }
    }

    let mut out = Vec::with_capacity(groups.len());
    for (line, count) in groups {
        if req.only_duplicates && count < 2 {
            continue;
        }
        if req.only_unique && count > 1 {
            continue;
        }
        if req.count {
            out.push(format!("{count:>7} {line}"));
        } else {
            out.push(line);
        }
    }

    Ok(TextLinesResponse {
        path: rel,
        lines: out,
        truncated,
    })
}
