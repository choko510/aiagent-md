//! Typed read-only filesystem operations: `ReadFile`, `ReadFileRange` (head/tail/range),
//! `ListDirectory`, `FileMetadata`, `CountLines`, and `DiskUsage`.

use crate::encoding::{decode_bytes, is_binary_sample, resolve_encoding_mode, EncodingMode};
use crate::native::{
    CountLinesRequest, CountLinesResponse, DirectoryEntry, DiskUsageEntry, DiskUsageRequest,
    DiskUsageResponse, FileMetadataRequest, FileMetadataResponse, ListDirectoryRequest,
    ListDirectoryResponse, NativeError, NativeExecContext, RangeMode, ReadFileRangeRequest,
    ReadFileRangeResponse, ReadFileRequest, ReadFileResponse,
};
use std::collections::VecDeque;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::time::{SystemTime, UNIX_EPOCH};

const DEFAULT_MAX_DIR_ENTRIES: usize = 500;
const HARD_MAX_DIR_ENTRIES: usize = 5_000;
const MAX_COUNT_BYTES: u64 = 16 * 1024 * 1024;
const HARD_MAX_DU_ENTRIES: usize = 10_000;

fn system_time_to_epoch_ms(st: SystemTime) -> Option<u64> {
    st.duration_since(UNIX_EPOCH)
        .ok()
        .map(|d| d.as_millis() as u64)
}

fn parse_encoding(opt: Option<&str>) -> Result<EncodingMode, NativeError> {
    match opt {
        Some(label) => resolve_encoding_mode(label).map_err(NativeError::UnsupportedOption),
        None => Ok(EncodingMode::Auto),
    }
}

pub fn execute_read_file(
    ctx: &NativeExecContext<'_>,
    req: &ReadFileRequest,
) -> Result<ReadFileResponse, NativeError> {
    ctx.check_abort()?;
    let verified = ctx.fence.resolve_existing(Path::new(&req.path))?;
    let enc_mode = parse_encoding(req.encoding.as_deref())?;
    let cap = req
        .max_bytes
        .unwrap_or_else(|| ctx.config.effective_max_output_bytes())
        .min(ctx.config.effective_max_output_bytes());

    let (bytes, truncated) = ctx
        .provider
        .read_file_bounded_cancellable(ctx.fence, &verified, cap, ctx.cancel)?;
    if is_binary_sample(&bytes) {
        return Err(NativeError::BinaryFile(
            ctx.fence.relative_display(&verified),
        ));
    }
    let decoded = decode_bytes(&bytes, enc_mode, None);
    Ok(ReadFileResponse {
        path: ctx.fence.relative_display(&verified),
        bytes_returned: decoded.text.len(),
        content: decoded.text,
        encoding_used: decoded.encoding_used.to_owned(),
        invalid_sequences: decoded.invalid_sequences,
        truncated,
    })
}

pub fn execute_read_file_range(
    ctx: &NativeExecContext<'_>,
    req: &ReadFileRangeRequest,
) -> Result<ReadFileRangeResponse, NativeError> {
    ctx.check_abort()?;
    let verified = ctx.fence.resolve_existing(Path::new(&req.path))?;
    let enc_mode = parse_encoding(req.encoding.as_deref())?;
    let cap = req
        .max_bytes
        .unwrap_or_else(|| ctx.config.effective_max_output_bytes())
        .min(ctx.config.effective_max_output_bytes());

    // Read up to 4x output cap (bounded by 4 MiB) so tail/range on medium files works cleanly.
    let read_cap = cap
        .saturating_mul(4)
        .min(crate::config::HARD_MAX_OUTPUT_BYTES);
    let (bytes, read_truncated) = ctx
        .provider
        .read_file_bounded_cancellable(ctx.fence, &verified, read_cap, ctx.cancel)?;
    if is_binary_sample(&bytes) {
        return Err(NativeError::BinaryFile(
            ctx.fence.relative_display(&verified),
        ));
    }
    let decoded = decode_bytes(&bytes, enc_mode, None);
    let all_lines: Vec<&str> = decoded.text.lines().collect();
    let total_lines = all_lines.len();

    let (start_idx, end_idx) = match req.range {
        RangeMode::Head { lines } => (0, lines.min(total_lines)),
        RangeMode::Tail { lines } => (total_lines.saturating_sub(lines), total_lines),
        RangeMode::Lines {
            start_line,
            end_line,
        } => {
            if start_line == 0 || end_line < start_line {
                return Err(NativeError::InvalidInput(
                    "INVALID_LINE_RANGE_1_BASED".into(),
                ));
            }
            let s = (start_line - 1).min(total_lines);
            let e = end_line.min(total_lines);
            (s, e)
        }
    };

    let mut content = String::new();
    let mut truncated = read_truncated;
    for (idx, line) in all_lines[start_idx..end_idx].iter().enumerate() {
        let addition = line.len() + usize::from(idx > 0);
        if content.len() + addition > cap {
            truncated = true;
            break;
        }
        if idx > 0 {
            content.push('\n');
        }
        content.push_str(line);
    }

    Ok(ReadFileRangeResponse {
        path: ctx.fence.relative_display(&verified),
        start_line: if start_idx < end_idx {
            start_idx + 1
        } else {
            0
        },
        end_line: end_idx,
        total_lines,
        content,
        encoding_used: decoded.encoding_used.to_owned(),
        truncated,
    })
}

pub fn execute_list_directory(
    ctx: &NativeExecContext<'_>,
    req: &ListDirectoryRequest,
) -> Result<ListDirectoryResponse, NativeError> {
    ctx.check_abort()?;
    let target_arg = req.path.as_deref().unwrap_or("");
    let (target, dir_entries) = ctx.fence.read_dir_in_workspace(Path::new(target_arg))?;
    let max_entries = req
        .max_entries
        .unwrap_or(DEFAULT_MAX_DIR_ENTRIES)
        .clamp(1, HARD_MAX_DIR_ENTRIES);

    let mut raw_entries: Vec<DirectoryEntry> = Vec::new();
    let mut truncated = false;
    for entry in dir_entries {
        ctx.check_abort()?;
        if !req.include_hidden && entry.name.starts_with('.') {
            continue;
        }
        if raw_entries.len() >= max_entries {
            truncated = true;
            break;
        }
        raw_entries.push(DirectoryEntry {
            name: entry.name,
            path: ctx.fence.relative_display(&entry.path),
            is_dir: entry.is_dir,
            is_file: entry.is_file,
            size_bytes: entry.size_bytes,
            modified_epoch_ms: entry.modified_epoch_ms,
        });
    }

    raw_entries.sort_by(|a, b| a.name.cmp(&b.name));
    Ok(ListDirectoryResponse {
        directory: ctx.fence.relative_display(&target),
        entries: raw_entries,
        truncated,
    })
}

pub fn execute_file_metadata(
    ctx: &NativeExecContext<'_>,
    req: &FileMetadataRequest,
) -> Result<FileMetadataResponse, NativeError> {
    ctx.check_abort()?;
    let (verified, meta) = ctx.fence.metadata_in_workspace(Path::new(&req.path))?;
    Ok(FileMetadataResponse {
        path: ctx.fence.relative_display(&verified),
        is_file: meta.is_file(),
        is_dir: meta.is_dir(),
        size_bytes: meta.len(),
        readonly: meta.permissions().readonly(),
        modified_epoch_ms: meta.modified().ok().and_then(system_time_to_epoch_ms),
    })
}

pub fn execute_count_lines(
    ctx: &NativeExecContext<'_>,
    req: &CountLinesRequest,
) -> Result<CountLinesResponse, NativeError> {
    ctx.check_abort()?;
    let (verified, mut file) = ctx.fence.open_file_in_workspace(Path::new(&req.path))?;
    let meta = file
        .metadata()
        .map_err(|e| NativeError::Io(format!("metadata {}: {e}", verified.display())))?;
    if !meta.is_file() {
        return Err(NativeError::InvalidInput("TARGET_NOT_REGULAR_FILE".into()));
    }
    if meta.len() > MAX_COUNT_BYTES {
        return Err(NativeError::InvalidInput("FILE_TOO_LARGE_FOR_COUNT".into()));
    }

    let mut lines: u64 = 0;
    let mut words: u64 = 0;
    let mut bytes: u64 = 0;
    let mut in_word = false;
    let mut buf = [0u8; 32 * 1024];

    loop {
        ctx.check_abort()?;
        let n = file
            .read(&mut buf)
            .map_err(|e| NativeError::Io(format!("read {}: {e}", verified.display())))?;
        if n == 0 {
            break;
        }
        let chunk = &buf[..n];
        bytes = bytes.saturating_add(n as u64);
        if bytes > MAX_COUNT_BYTES {
            return Err(NativeError::InvalidInput("FILE_TOO_LARGE_FOR_COUNT".into()));
        }
        lines = lines.saturating_add(memchr::memchr_iter(b'\n', chunk).count() as u64);
        for &b in chunk {
            let ws = b.is_ascii_whitespace();
            if ws {
                in_word = false;
            } else if !in_word {
                in_word = true;
                words = words.saturating_add(1);
            }
        }
    }

    Ok(CountLinesResponse {
        path: ctx.fence.relative_display(&verified),
        lines,
        words,
        bytes,
    })
}

pub fn execute_disk_usage(
    ctx: &NativeExecContext<'_>,
    req: &DiskUsageRequest,
) -> Result<DiskUsageResponse, NativeError> {
    ctx.check_abort()?;
    let target_arg = req.path.as_deref().unwrap_or("");
    let (target, root_meta) = ctx.fence.metadata_in_workspace(Path::new(target_arg))?;
    let max_depth = req.max_depth.unwrap_or(6).min(32);
    let max_entries = req
        .max_entries
        .unwrap_or(1_000)
        .clamp(1, HARD_MAX_DU_ENTRIES);

    let mut total_bytes: u64 = 0;
    let mut file_count: u64 = 0;
    let mut entries: Vec<DiskUsageEntry> = Vec::new();
    let mut truncated = false;

    if root_meta.is_file() {
        total_bytes = root_meta.len();
        file_count = 1;
        entries.push(DiskUsageEntry {
            path: ctx.fence.relative_display(&target),
            bytes: root_meta.len(),
            is_dir: false,
        });
    } else if root_meta.is_dir() {
        let mut queue: VecDeque<(PathBuf, usize)> = VecDeque::new();
        queue.push_back((target.clone(), 0));

        while let Some((dir, depth)) = queue.pop_front() {
            ctx.check_abort()?;
            if depth > max_depth {
                continue;
            }
            let Ok((_, dir_entries)) = ctx.fence.read_dir_in_workspace(&dir) else {
                continue;
            };
            for entry in dir_entries {
                ctx.check_abort()?;
                if entry.is_file {
                    total_bytes = total_bytes.saturating_add(entry.size_bytes);
                    file_count = file_count.saturating_add(1);
                    if entries.len() < max_entries {
                        entries.push(DiskUsageEntry {
                            path: ctx.fence.relative_display(&entry.path),
                            bytes: entry.size_bytes,
                            is_dir: false,
                        });
                    } else {
                        truncated = true;
                    }
                } else if entry.is_dir && depth < max_depth {
                    queue.push_back((entry.path, depth + 1));
                }
            }
        }
    }

    entries.sort_by(|a, b| b.bytes.cmp(&a.bytes).then_with(|| a.path.cmp(&b.path)));
    Ok(DiskUsageResponse {
        root: ctx.fence.relative_display(&target),
        total_bytes,
        file_count,
        entries,
        truncated,
    })
}
