//! Typed read-only built-in command router and execution entry point.

pub mod diff;
pub mod fs_ops;
pub mod search;
pub mod text_ops;

use crate::config::{CancelToken, NativeExecConfig};
use crate::native::{
    DirectFsProvider, FileContentProvider, NativeError, NativeExecContext, NativeOperation,
    NativeResult,
};
use crate::security::WorkspacePathFence;
use std::time::Instant;

/// Executes a single typed read-only [`NativeOperation`] inside `fence` using `provider`.
pub fn execute_native_operation(
    config: &NativeExecConfig,
    fence: &WorkspacePathFence,
    provider: &dyn FileContentProvider,
    operation: &NativeOperation,
    cancel: Option<&CancelToken>,
) -> Result<NativeResult, NativeError> {
    if !config.enabled {
        return Err(NativeError::Disabled);
    }
    let ctx = NativeExecContext {
        config,
        fence,
        provider,
        cancel,
        deadline: Instant::now() + config.effective_timeout(),
    };
    ctx.check_abort()?;

    match operation {
        NativeOperation::SearchText(req) => {
            search::execute_search_text(&ctx, req).map(NativeResult::SearchText)
        }
        NativeOperation::FindFiles(req) => {
            search::execute_find_files(&ctx, req).map(NativeResult::FindFiles)
        }
        NativeOperation::ListDirectory(req) => {
            fs_ops::execute_list_directory(&ctx, req).map(NativeResult::ListDirectory)
        }
        NativeOperation::ReadFile(req) => {
            fs_ops::execute_read_file(&ctx, req).map(NativeResult::ReadFile)
        }
        NativeOperation::ReadFileRange(req) => {
            fs_ops::execute_read_file_range(&ctx, req).map(NativeResult::ReadFileRange)
        }
        NativeOperation::FileMetadata(req) => {
            fs_ops::execute_file_metadata(&ctx, req).map(NativeResult::FileMetadata)
        }
        NativeOperation::CountLines(req) => {
            fs_ops::execute_count_lines(&ctx, req).map(NativeResult::CountLines)
        }
        NativeOperation::DiskUsage(req) => {
            fs_ops::execute_disk_usage(&ctx, req).map(NativeResult::DiskUsage)
        }
        NativeOperation::SortLines(req) => {
            text_ops::execute_sort_lines(&ctx, req).map(NativeResult::SortLines)
        }
        NativeOperation::UniqueLines(req) => {
            text_ops::execute_unique_lines(&ctx, req).map(NativeResult::UniqueLines)
        }
        NativeOperation::CompareFiles(req) => {
            diff::execute_compare_files(&ctx, req).map(NativeResult::CompareFiles)
        }
    }
}

/// Reads bounded file bytes for text operations, bypassing binary negative-cache sentinels
/// when the caller explicitly requested BOM-less UTF-16LE/UTF-16BE decoding.
pub(crate) fn read_text_bytes_for_encoding(
    ctx: &NativeExecContext<'_>,
    verified: &std::path::Path,
    cap: usize,
    enc_mode: crate::encoding::EncodingMode,
) -> Result<(std::sync::Arc<Vec<u8>>, bool), NativeError> {
    let explicit_utf16 = matches!(
        enc_mode,
        crate::encoding::EncodingMode::Explicit(enc)
            if enc == encoding_rs::UTF_16LE || enc == encoding_rs::UTF_16BE
    );
    let (bytes, truncated) = if explicit_utf16 {
        ctx.provider
            .read_file_bounded_raw_cancellable(ctx.fence, verified, cap, ctx.cancel)?
    } else {
        ctx.provider
            .read_file_bounded_cancellable(ctx.fence, verified, cap, ctx.cancel)?
    };
    if crate::encoding::is_binary_sample_for_mode(&bytes, enc_mode) {
        return Err(NativeError::BinaryFile(
            ctx.fence.relative_display(verified),
        ));
    }
    Ok((bytes, truncated))
}

/// Convenience helper using [`DirectFsProvider`] (no cache).
pub fn execute_native_direct(
    config: &NativeExecConfig,
    fence: &WorkspacePathFence,
    operation: &NativeOperation,
    cancel: Option<&CancelToken>,
) -> Result<NativeResult, NativeError> {
    execute_native_operation(config, fence, &DirectFsProvider, operation, cancel)
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::native::*;
    use crate::security::ExecSecurityError;
    use tempfile::tempdir;

    fn setup_workspace() -> (tempfile::TempDir, WorkspacePathFence, NativeExecConfig) {
        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();
        std::fs::create_dir_all(root.join("src")).unwrap();
        std::fs::create_dir_all(root.join(".ssh")).unwrap();
        std::fs::write(
            root.join("src/main.rs"),
            "fn main() {\n    println!(\"hello\");\n    // TODO: check\n}\n",
        )
        .unwrap();
        std::fs::write(
            root.join("src/alt.rs"),
            "fn main() {\n    println!(\"world\");\n    // TODO: check\n}\n",
        )
        .unwrap();
        std::fs::write(root.join("nums.txt"), "10\n2\n2\n1\n10\n").unwrap();
        // Shift_JIS (CP932): "日本語テスト"
        let (sjis_bytes, _, _) = encoding_rs::SHIFT_JIS.encode("日本語テスト\n");
        std::fs::write(root.join("cp932.txt"), sjis_bytes.as_ref()).unwrap();
        std::fs::write(root.join("bin.dat"), b"ELF\0\x01\x02\x03").unwrap();
        std::fs::write(root.join(".ssh/id_rsa"), "PRIVATE KEY").unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cfg = NativeExecConfig::enabled_default();
        (dir, fence, cfg)
    }

    #[test]
    fn disabled_config_fails_closed() {
        let (_dir, fence, _) = setup_workspace();
        let disabled = NativeExecConfig::disabled();
        let op = NativeOperation::ListDirectory(ListDirectoryRequest {
            path: None,
            include_hidden: false,
            max_entries: None,
        });
        assert_eq!(
            execute_native_direct(&disabled, &fence, &op, None).unwrap_err(),
            NativeError::Disabled
        );
    }

    #[test]
    fn all_readonly_operations_work_and_preserve_security_boundaries() {
        let (_dir, fence, cfg) = setup_workspace();

        // 1. ReadFile + CP932
        let r = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ReadFile(ReadFileRequest {
                path: "cp932.txt".into(),
                max_bytes: None,
                encoding: Some("cp932".into()),
            }),
            None,
        )
        .unwrap();
        let NativeResult::ReadFile(rf) = r else {
            panic!("expected ReadFile");
        };
        assert_eq!(rf.content.trim(), "日本語テスト");
        assert_eq!(rf.encoding_used, "Shift_JIS");

        // 2. Binary file rejected
        let bin_err = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ReadFile(ReadFileRequest {
                path: "bin.dat".into(),
                max_bytes: None,
                encoding: None,
            }),
            None,
        )
        .unwrap_err();
        assert!(matches!(bin_err, NativeError::BinaryFile(_)));

        // 3. ReadFileRange (Head / Tail / Lines)
        let r_range = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ReadFileRange(ReadFileRangeRequest {
                path: "src/main.rs".into(),
                range: RangeMode::Lines {
                    start_line: 2,
                    end_line: 3,
                },
                max_bytes: None,
                encoding: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::ReadFileRange(rr) = r_range else {
            panic!("expected ReadFileRange");
        };
        assert_eq!(rr.start_line, 2);
        assert_eq!(rr.end_line, 3);
        assert!(rr.content.contains("println!(\"hello\")"));

        // 4. SearchText (ignores .ssh and binary)
        let s = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::SearchText(SearchTextRequest {
                pattern: "TODO".into(),
                path: None,
                fixed_strings: true,
                case_insensitive: false,
                glob: Some("*.rs".into()),
                include_hidden: true,
                no_ignore: false,
                max_matches: Some(10),
                encoding: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::SearchText(st) = s else {
            panic!("expected SearchText");
        };
        assert_eq!(st.matches.len(), 2);

        // 5. FindFiles (skips .ssh)
        let f = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::FindFiles(FindFilesRequest {
                path: None,
                glob: None,
                extension: Some("rs".into()),
                files_only: true,
                dirs_only: false,
                include_hidden: true,
                no_ignore: false,
                max_depth: None,
                max_results: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::FindFiles(ff) = f else {
            panic!("expected FindFiles");
        };
        assert_eq!(ff.entries.len(), 2);
        assert!(ff.entries.iter().all(|e| !e.path.contains(".ssh")));

        // 6. ListDirectory + FileMetadata + CountLines + DiskUsage
        let ls = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ListDirectory(ListDirectoryRequest {
                path: None,
                include_hidden: true,
                max_entries: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::ListDirectory(ldr) = ls else {
            panic!("expected ListDirectory");
        };
        assert!(ldr.entries.iter().all(|e| e.name != ".ssh"));

        let meta = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::FileMetadata(FileMetadataRequest {
                path: "src/main.rs".into(),
            }),
            None,
        )
        .unwrap();
        let NativeResult::FileMetadata(fm) = meta else {
            panic!("expected FileMetadata");
        };
        assert!(fm.is_file);
        assert!(fm.size_bytes > 0);

        let wc = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::CountLines(CountLinesRequest {
                path: "src/main.rs".into(),
            }),
            None,
        )
        .unwrap();
        let NativeResult::CountLines(cl) = wc else {
            panic!("expected CountLines");
        };
        assert_eq!(cl.lines, 4);

        let du = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::DiskUsage(DiskUsageRequest {
                path: None,
                max_depth: Some(4),
                max_entries: Some(100),
            }),
            None,
        )
        .unwrap();
        let NativeResult::DiskUsage(dur) = du else {
            panic!("expected DiskUsage");
        };
        assert!(dur.total_bytes > 0);
        assert!(dur.entries.iter().all(|e| !e.path.contains(".ssh")));

        // 7. SortLines + UniqueLines
        let sorted = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::SortLines(SortLinesRequest {
                path: "nums.txt".into(),
                reverse: false,
                numeric: true,
                case_insensitive: false,
                unique: true,
                encoding: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::SortLines(sl) = sorted else {
            panic!("expected SortLines");
        };
        assert_eq!(sl.lines, vec!["1", "2", "10"]);

        let uniq = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::UniqueLines(UniqueLinesRequest {
                path: "nums.txt".into(),
                count: false,
                only_duplicates: true,
                only_unique: false,
                case_insensitive: false,
                encoding: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::UniqueLines(ul) = uniq else {
            panic!("expected UniqueLines");
        };
        assert_eq!(ul.lines, vec!["2"]);

        // 8. CompareFiles (Myers-Hirschberg diff)
        let diff = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::CompareFiles(CompareFilesRequest {
                left_path: "src/main.rs".into(),
                right_path: "src/alt.rs".into(),
                ignore_case: false,
                ignore_whitespace: false,
                encoding: None,
            }),
            None,
        )
        .unwrap();
        let NativeResult::CompareFiles(cf) = diff else {
            panic!("expected CompareFiles");
        };
        assert!(!cf.identical);
        assert_eq!(cf.additions, 1);
        assert_eq!(cf.deletions, 1);
    }

    #[test]
    fn rejects_traversal_sensitive_paths_unknown_json_fields_and_cancel() {
        let (_dir, fence, cfg) = setup_workspace();

        // Unknown option rejected by deny_unknown_fields
        let bad_json = serde_json::json!({
            "op": "read_file",
            "path": "src/main.rs",
            "unsupportedFlag": true
        });
        assert!(serde_json::from_value::<NativeOperation>(bad_json).is_err());

        // Path traversal rejected
        let trav_err = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ReadFile(ReadFileRequest {
                path: "../etc/passwd".into(),
                max_bytes: None,
                encoding: None,
            }),
            None,
        )
        .unwrap_err();
        assert!(matches!(
            trav_err,
            NativeError::Security(ExecSecurityError::InvalidPath(_))
        ));

        // Sensitive path rejected
        let sens_err = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ReadFile(ReadFileRequest {
                path: ".ssh/id_rsa".into(),
                max_bytes: None,
                encoding: None,
            }),
            None,
        )
        .unwrap_err();
        assert!(matches!(
            sens_err,
            NativeError::Security(ExecSecurityError::SensitivePathDenied(_))
        ));

        // Pre-cancelled token rejected immediately
        let token = CancelToken::new();
        token.cancel();
        let cancel_err = execute_native_direct(
            &cfg,
            &fence,
            &NativeOperation::ListDirectory(ListDirectoryRequest {
                path: None,
                include_hidden: false,
                max_entries: None,
            }),
            Some(&token),
        )
        .unwrap_err();
        assert_eq!(cancel_err, NativeError::Cancelled);
    }

    #[test]
    fn r10_encoding_regression_uncached_and_cached_utf8_cp932_utf16_explicit() {
        use crate::cache::{CacheScopeKey, ScopedWorkspaceCache};

        let dir = tempdir().unwrap();
        let root = dir.path().canonicalize().unwrap();

        // Fixtures:
        // 1. UTF-8 multi-byte ("a日本語\n")
        std::fs::write(root.join("utf8.txt"), "a日本語\n").unwrap();
        // 2. CP932 kanji ("日本語テスト\n")
        let (sjis_kanji, _, _) = encoding_rs::SHIFT_JIS.encode("日本語テスト\n");
        std::fs::write(root.join("cp932_kanji.txt"), sjis_kanji.as_ref()).unwrap();
        // 3. CP932 ASCII + half-width katakana 0xC2 ('ﾂ') + 0xC3 ('ﾃ')
        std::fs::write(root.join("cp932_hw.txt"), [b'a', b'b', b'c', 0xC2, 0xC3]).unwrap();
        // 4. UTF-16LE with BOM ("あい\n")
        std::fs::write(
            root.join("utf16le_bom.txt"),
            [0xFF, 0xFE, 0x42, 0x30, 0x44, 0x30, 0x0A, 0x00],
        )
        .unwrap();
        // 5. UTF-16BE with BOM ("あい\n")
        std::fs::write(
            root.join("utf16be_bom.txt"),
            [0xFE, 0xFF, 0x30, 0x42, 0x30, 0x44, 0x00, 0x0A],
        )
        .unwrap();
        // 6. BOM-less UTF-16LE ("aあ")
        std::fs::write(root.join("utf16le_nobom.txt"), [0x61, 0x00, 0x42, 0x30]).unwrap();
        // 7. BOM-less UTF-16BE ("aあ")
        std::fs::write(root.join("utf16be_nobom.txt"), [0x00, 0x61, 0x30, 0x42]).unwrap();

        let fence = WorkspacePathFence::new(&root).unwrap();
        let cfg = NativeExecConfig::enabled_default();

        let cache = ScopedWorkspaceCache::new(true, 4 * 1024 * 1024);
        let scope = CacheScopeKey {
            device_id: "dev-r10".into(),
            owner_user_id: "u1".into(),
            tenant_id: "t1".into(),
            workspace_id: "w1".into(),
            workspace_root_identity: fence.root().to_string_lossy().into_owned(),
            policy_generation: 1,
        };
        let cached_provider = cache.provider_for(scope, fence.clone());

        let assert_suite = |provider: &dyn FileContentProvider| {
            // A. UTF-8 truncated at 3 bytes (mid-character of '日') -> trims cleanly to "a".
            let NativeResult::ReadFile(r_u8) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf8.txt".into(),
                    max_bytes: Some(3),
                    encoding: None,
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(r_u8.truncated);
            assert_eq!(r_u8.content, "a");
            assert_eq!(r_u8.encoding_used, "utf-8");
            assert_eq!(r_u8.invalid_sequences, 0);

            // B. Explicit UTF-8 with truncation -> trims cleanly to "a".
            let NativeResult::ReadFile(r_u8_exp) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf8.txt".into(),
                    max_bytes: Some(3),
                    encoding: Some("utf-8".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(r_u8_exp.truncated);
            assert_eq!(r_u8_exp.content, "a");
            assert_eq!(r_u8_exp.invalid_sequences, 0);

            // C. EncodingMode::None preserves raw bytes (lossy replacement at split UTF-8).
            let NativeResult::ReadFile(r_none) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf8.txt".into(),
                    max_bytes: Some(3),
                    encoding: Some("none".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(r_none.truncated);
            assert_eq!(r_none.content, "a\u{FFFD}");
            assert_eq!(r_none.invalid_sequences, 1);

            // D. CP932 kanji with explicit encoding ("cp932").
            let NativeResult::ReadFile(r_cp932) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "cp932_kanji.txt".into(),
                    max_bytes: None,
                    encoding: Some("cp932".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(!r_cp932.truncated);
            assert_eq!(r_cp932.content, "日本語テスト\n");
            assert_eq!(r_cp932.encoding_used, "Shift_JIS");
            assert_eq!(r_cp932.invalid_sequences, 0);

            // E. CP932 ASCII + half-width katakana 0xC2 truncated at 4 bytes with explicit "cp932" -> "abcﾂ".
            let NativeResult::ReadFile(r_hw) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "cp932_hw.txt".into(),
                    max_bytes: Some(4),
                    encoding: Some("cp932".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(r_hw.truncated);
            assert_eq!(r_hw.content, "abcﾂ");
            assert_eq!(r_hw.encoding_used, "Shift_JIS");
            assert_eq!(r_hw.invalid_sequences, 0);

            // F. UTF-16LE with BOM (Auto, truncated at 4 bytes -> "あ").
            let NativeResult::ReadFile(r_u16le) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf16le_bom.txt".into(),
                    max_bytes: Some(4),
                    encoding: None,
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(r_u16le.truncated);
            assert_eq!(r_u16le.content, "あ");
            assert_eq!(r_u16le.encoding_used, "UTF-16LE");
            assert_eq!(r_u16le.invalid_sequences, 0);

            // G. UTF-16BE with BOM (Auto, full -> "あい\n").
            let NativeResult::ReadFile(r_u16be) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf16be_bom.txt".into(),
                    max_bytes: None,
                    encoding: None,
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert!(!r_u16be.truncated);
            assert_eq!(r_u16be.content, "あい\n");
            assert_eq!(r_u16be.encoding_used, "UTF-16BE");
            assert_eq!(r_u16be.invalid_sequences, 0);

            // H. BOM-less UTF-16LE & UTF-16BE with explicit encoding -> "aあ".
            let NativeResult::ReadFile(r_u16le_nb) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf16le_nobom.txt".into(),
                    max_bytes: None,
                    encoding: Some("utf-16le".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert_eq!(r_u16le_nb.content, "aあ");
            assert_eq!(r_u16le_nb.encoding_used, "UTF-16LE");
            assert_eq!(r_u16le_nb.invalid_sequences, 0);

            let NativeResult::ReadFile(r_u16be_nb) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::ReadFile(ReadFileRequest {
                    path: "utf16be_nobom.txt".into(),
                    max_bytes: None,
                    encoding: Some("utf-16be".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected ReadFile");
            };
            assert_eq!(r_u16be_nb.content, "aあ");
            assert_eq!(r_u16be_nb.encoding_used, "UTF-16BE");
            assert_eq!(r_u16be_nb.invalid_sequences, 0);

            // I. SearchText on CP932 with explicit encoding finds Japanese text.
            let NativeResult::SearchText(s_cp932) = execute_native_operation(
                &cfg,
                &fence,
                provider,
                &NativeOperation::SearchText(SearchTextRequest {
                    pattern: "テスト".into(),
                    path: Some("cp932_kanji.txt".into()),
                    glob: None,
                    case_insensitive: false,
                    fixed_strings: true,
                    max_matches: Some(10),
                    include_hidden: false,
                    no_ignore: false,
                    encoding: Some("cp932".into()),
                }),
                None,
            )
            .unwrap() else {
                panic!("expected SearchText");
            };
            assert_eq!(s_cp932.matches.len(), 1);
            assert_eq!(s_cp932.matches[0].line, "日本語テスト");
        };

        // 1. Uncached path (DirectFsProvider)
        assert_suite(&DirectFsProvider);

        // 2. Cached path (cache-miss first via execute_native_operation, including Auto read of
        //    BOM-less UTF-16 populating binary negative-cache, then explicit UTF-16 read & cache-hit slicing).
        let auto_nobom_err = execute_native_operation(
            &cfg,
            &fence,
            &cached_provider,
            &NativeOperation::ReadFile(ReadFileRequest {
                path: "utf16le_nobom.txt".into(),
                max_bytes: None,
                encoding: None,
            }),
            None,
        )
        .unwrap_err();
        assert!(matches!(auto_nobom_err, NativeError::BinaryFile(_)));

        // First pass exercises cache-miss reads (and raw fallback after binary negative-cache hit on utf16le_nobom.txt).
        assert_suite(&cached_provider);
        assert!(cache.stats().misses >= 5);

        // Populate full entries for bounded-read fixtures so next pass exercises cache-hit slicing.
        for name in ["utf8.txt", "cp932_hw.txt", "utf16le_bom.txt"] {
            let p = fence.resolve_existing(std::path::Path::new(name)).unwrap();
            let _ = cached_provider.read_file_bounded(&fence, &p, 4096).unwrap();
        }
        let hits_before = cache.stats().hits;
        assert_suite(&cached_provider);
        assert!(cache.stats().hits > hits_before);
    }
}
