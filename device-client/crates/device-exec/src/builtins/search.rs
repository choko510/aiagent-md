//! Typed read-only workspace search & file discovery (`SearchText` / `FindFiles`),
//! backed by `grep-regex`, `grep-searcher`, `ignore`, and `glob` with strict workspace fencing.

use crate::encoding::{decode_bytes, is_binary_sample, resolve_encoding_mode, EncodingMode};
use crate::native::{
    FindFilesRequest, FindFilesResponse, FoundEntry, NativeError, NativeExecContext, SearchMatch,
    SearchTextRequest, SearchTextResponse,
};
use crate::security::{is_reparse_or_symlink, is_sensitive_component};
use grep_regex::RegexMatcherBuilder;
use grep_searcher::sinks::UTF8;
use grep_searcher::SearcherBuilder;
use ignore::WalkBuilder;
use std::path::Path;

const DEFAULT_MAX_MATCHES: usize = 200;
const HARD_MAX_MATCHES: usize = 2_000;
const DEFAULT_MAX_FILES: usize = 500;
const HARD_MAX_FILES: usize = 5_000;
const MAX_SEARCH_FILE_BYTES: usize = 2 * 1024 * 1024;

pub fn execute_search_text(
    ctx: &NativeExecContext<'_>,
    req: &SearchTextRequest,
) -> Result<SearchTextResponse, NativeError> {
    ctx.check_abort()?;
    if req.pattern.is_empty() {
        return Err(NativeError::InvalidInput("EMPTY_SEARCH_PATTERN".into()));
    }
    let root = match req.path.as_deref() {
        Some(p) if !p.is_empty() => ctx.fence.resolve_existing(Path::new(p))?,
        _ => ctx.fence.root().to_path_buf(),
    };
    let enc_mode = match req.encoding.as_deref() {
        Some(label) => resolve_encoding_mode(label).map_err(NativeError::UnsupportedOption)?,
        None => EncodingMode::Auto,
    };
    let glob_pat = match req.glob.as_deref() {
        Some(g) if !g.is_empty() => Some(
            glob::Pattern::new(g)
                .map_err(|e| NativeError::InvalidInput(format!("INVALID_GLOB: {e}")))?,
        ),
        _ => None,
    };

    let matcher = RegexMatcherBuilder::new()
        .fixed_strings(req.fixed_strings)
        .case_insensitive(req.case_insensitive)
        .build(&req.pattern)
        .map_err(|e| NativeError::InvalidInput(format!("INVALID_REGEX: {e}")))?;

    let max_matches = req
        .max_matches
        .unwrap_or(DEFAULT_MAX_MATCHES)
        .clamp(1, HARD_MAX_MATCHES);
    let max_output_bytes = ctx.config.effective_max_output_bytes();

    let mut matches: Vec<SearchMatch> = Vec::new();
    let mut files_searched: usize = 0;
    let mut output_bytes: usize = 0;
    let mut truncated = false;

    let mut searcher = SearcherBuilder::new().line_number(true).build();

    let mut walk_builder = WalkBuilder::new(&root);
    walk_builder
        .follow_links(false)
        .hidden(!req.include_hidden)
        .git_ignore(!req.no_ignore)
        .git_global(false)
        .git_exclude(!req.no_ignore)
        .ignore(!req.no_ignore)
        .filter_entry(|entry| {
            let not_sensitive = entry
                .file_name()
                .to_str()
                .map(|n| !is_sensitive_component(n))
                .unwrap_or(true);
            not_sensitive && !is_reparse_or_symlink(entry.path()).unwrap_or(true)
        });

    for entry in walk_builder.build().flatten() {
        ctx.check_abort()?;
        let path = entry.path();
        if is_reparse_or_symlink(path).unwrap_or(true) {
            continue;
        }
        let Ok(meta) = entry.metadata() else {
            continue;
        };
        if !meta.is_file() {
            continue;
        }
        let rel = ctx.fence.relative_display(path);
        if let Some(ref pat) = glob_pat {
            let name_match = path
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| pat.matches(n));
            if !pat.matches(&rel) && !name_match {
                continue;
            }
        }

        let Ok((raw_bytes, _)) = ctx.provider.read_file_bounded_cancellable(
            ctx.fence,
            path,
            MAX_SEARCH_FILE_BYTES,
            ctx.cancel,
        ) else {
            continue;
        };
        if is_binary_sample(&raw_bytes) {
            continue;
        }
        files_searched += 1;

        let decoded = decode_bytes(&raw_bytes, enc_mode, None);
        let slice = decoded.text.as_bytes();
        let _ = searcher.search_slice(
            &matcher,
            slice,
            UTF8(|line_num, line_text| {
                if matches.len() >= max_matches || output_bytes >= max_output_bytes {
                    truncated = true;
                    return Ok(false);
                }
                let trimmed = line_text.trim_end_matches(&['\r', '\n'][..]).to_owned();
                output_bytes = output_bytes.saturating_add(trimmed.len() + rel.len() + 16);
                matches.push(SearchMatch {
                    path: rel.clone(),
                    line_number: line_num,
                    line: trimmed,
                });
                Ok(true)
            }),
        );

        if truncated {
            break;
        }
    }

    Ok(SearchTextResponse {
        matches,
        files_searched,
        truncated,
    })
}

pub fn execute_find_files(
    ctx: &NativeExecContext<'_>,
    req: &FindFilesRequest,
) -> Result<FindFilesResponse, NativeError> {
    ctx.check_abort()?;
    if req.files_only && req.dirs_only {
        return Err(NativeError::InvalidInput(
            "FILES_ONLY_AND_DIRS_ONLY_CONFLICT".into(),
        ));
    }
    let root = match req.path.as_deref() {
        Some(p) if !p.is_empty() => ctx.fence.resolve_existing(Path::new(p))?,
        _ => ctx.fence.root().to_path_buf(),
    };
    let glob_pat = match req.glob.as_deref() {
        Some(g) if !g.is_empty() => Some(
            glob::Pattern::new(g)
                .map_err(|e| NativeError::InvalidInput(format!("INVALID_GLOB: {e}")))?,
        ),
        _ => None,
    };
    let ext_filter = req
        .extension
        .as_deref()
        .map(|e| e.trim_start_matches('.').to_ascii_lowercase());

    let max_results = req
        .max_results
        .unwrap_or(DEFAULT_MAX_FILES)
        .clamp(1, HARD_MAX_FILES);

    let mut walk_builder = WalkBuilder::new(&root);
    walk_builder
        .follow_links(false)
        .hidden(!req.include_hidden)
        .git_ignore(!req.no_ignore)
        .git_global(false)
        .git_exclude(!req.no_ignore)
        .ignore(!req.no_ignore)
        .max_depth(req.max_depth.map(|d| d.min(64)))
        .filter_entry(|entry| {
            let not_sensitive = entry
                .file_name()
                .to_str()
                .map(|n| !is_sensitive_component(n))
                .unwrap_or(true);
            not_sensitive && !is_reparse_or_symlink(entry.path()).unwrap_or(true)
        });

    let mut entries: Vec<FoundEntry> = Vec::new();
    let mut truncated = false;

    for entry in walk_builder.build().flatten() {
        ctx.check_abort()?;
        let path = entry.path();
        if path == root {
            continue;
        }
        if is_reparse_or_symlink(path).unwrap_or(true) {
            continue;
        }
        let Ok((_, meta)) = ctx.fence.metadata_in_workspace(path) else {
            continue;
        };
        let is_dir = meta.is_dir();
        if req.files_only && is_dir {
            continue;
        }
        if req.dirs_only && !is_dir {
            continue;
        }
        if let Some(ref ext) = ext_filter {
            let matches_ext = path
                .extension()
                .and_then(|e| e.to_str())
                .is_some_and(|e| e.eq_ignore_ascii_case(ext));
            if !matches_ext {
                continue;
            }
        }
        let rel = ctx.fence.relative_display(path);
        if let Some(ref pat) = glob_pat {
            let name_match = path
                .file_name()
                .and_then(|n| n.to_str())
                .is_some_and(|n| pat.matches(n));
            if !pat.matches(&rel) && !name_match {
                continue;
            }
        }

        if entries.len() >= max_results {
            truncated = true;
            break;
        }
        entries.push(FoundEntry {
            path: rel,
            is_dir,
            size_bytes: if is_dir { 0 } else { meta.len() },
        });
    }

    entries.sort_by(|a, b| a.path.cmp(&b.path));
    Ok(FindFilesResponse { entries, truncated })
}
