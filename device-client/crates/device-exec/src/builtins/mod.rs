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
}
