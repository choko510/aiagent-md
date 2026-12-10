//! Reproducible preliminary benchmark harness for `aiagent-device-exec`.
//! Measures cold vs warm cache reads, text search, sequential vs parallel batch,
//! and bounded process execution on the current host (no external benchmark crates).

use aiagent_device_exec::{
    execute_batch_blocking, execute_native_operation, BatchItem, BatchRequest, CacheScopeKey,
    FileContentProvider, NativeExecConfig, NativeOperation, ReadFileRequest, ScopedWorkspaceCache,
    SearchTextRequest, WorkspacePathFence,
};
#[cfg(unix)]
use aiagent_device_exec::{ProcessRunner, ProcessSpec};
use std::fs;
use std::sync::Arc;
#[cfg(unix)]
use std::time::Duration;
use std::time::Instant;

fn main() {
    let dir = tempfile::tempdir().expect("tempdir");
    let root = dir.path();

    // Populate 100 UTF-8 source files (~16 KiB each = ~1.6 MiB total)
    let block = "fn sample_handler(idx: usize) -> usize { idx.wrapping_mul(31) + 7 }\n".repeat(240);
    for i in 0..100 {
        let mut content = block.clone();
        if i % 10 == 0 {
            content.push_str("const TARGET_SENTINEL_TOKEN: &str = \"needle_match\";\n");
        }
        fs::write(root.join(format!("mod_{i:03}.rs")), content).expect("write");
    }

    let mut cfg = NativeExecConfig::disabled();
    cfg.enabled = true;
    cfg.cache_enabled = true;
    cfg.max_concurrency = 4;

    let fence = Arc::new(WorkspacePathFence::new(root).expect("fence"));
    let cache = ScopedWorkspaceCache::new(true, cfg.max_cache_bytes);
    let scope = CacheScopeKey {
        device_id: "bench-dev".into(),
        owner_user_id: "bench-user".into(),
        tenant_id: "bench-tenant".into(),
        workspace_id: "bench-ws".into(),
        workspace_root_identity: fence.root().to_string_lossy().into_owned(),
        policy_generation: 1,
    };
    let provider = cache.provider_for(scope.clone(), (*fence).clone());

    // 1. Cold vs Warm ReadFile (100 files)
    let t_cold_read = Instant::now();
    for i in 0..100 {
        let op = NativeOperation::ReadFile(ReadFileRequest {
            path: format!("mod_{i:03}.rs"),
            max_bytes: None,
            encoding: None,
        });
        execute_native_operation(&cfg, &fence, &provider, &op, None).expect("cold read");
    }
    let cold_read_ms = t_cold_read.elapsed().as_secs_f64() * 1000.0;

    let t_warm_read = Instant::now();
    for i in 0..100 {
        let op = NativeOperation::ReadFile(ReadFileRequest {
            path: format!("mod_{i:03}.rs"),
            max_bytes: None,
            encoding: None,
        });
        execute_native_operation(&cfg, &fence, &provider, &op, None).expect("warm read");
    }
    let warm_read_ms = t_warm_read.elapsed().as_secs_f64() * 1000.0;
    let cache_stats = cache.stats();

    // 2. SearchText across 100 files (warm)
    let search_op = NativeOperation::SearchText(SearchTextRequest {
        pattern: "TARGET_SENTINEL_TOKEN".into(),
        path: None,
        case_insensitive: false,
        fixed_strings: true,
        glob: Some("*.rs".into()),
        max_matches: Some(100),
        include_hidden: false,
        no_ignore: false,
        encoding: None,
    });
    let t_search = Instant::now();
    let _ = execute_native_operation(&cfg, &fence, &provider, &search_op, None).expect("search");
    let search_ms = t_search.elapsed().as_secs_f64() * 1000.0;

    // 3. Sequential vs Parallel Batch (16 search ops)
    let items: Vec<BatchItem> = (0..16)
        .map(|i| BatchItem {
            id: format!("s{i}"),
            operation: search_op.clone(),
            after: vec![],
            target_lock_key: None,
            timeout_ms: None,
        })
        .collect();
    let provider_arc: Arc<dyn FileContentProvider> =
        Arc::new(cache.provider_for(scope, (*fence).clone()));
    let auth = Arc::new(|_item: &BatchItem| Ok(()));

    let t_seq = Instant::now();
    let _ = execute_batch_blocking(
        Arc::new(cfg.clone()),
        Arc::clone(&fence),
        Arc::clone(&provider_arc),
        BatchRequest {
            items: items.clone(),
            max_concurrency: Some(1),
            fail_fast: false,
        },
        None,
        Arc::clone(&auth),
    )
    .expect("seq batch");
    let seq_batch_ms = t_seq.elapsed().as_secs_f64() * 1000.0;

    let t_par = Instant::now();
    let _ = execute_batch_blocking(
        Arc::new(cfg.clone()),
        Arc::clone(&fence),
        Arc::clone(&provider_arc),
        BatchRequest {
            items,
            max_concurrency: Some(4),
            fail_fast: false,
        },
        None,
        auth,
    )
    .expect("par batch");
    let par_batch_ms = t_par.elapsed().as_secs_f64() * 1000.0;

    // 4. Bounded ProcessRunner spawn (10 iterations of /bin/echo on Unix)
    #[cfg(unix)]
    let proc_avg_ms = {
        let bin_path = &fs::canonicalize("/bin/echo").expect("canonical echo");
        let digest = aiagent_device_exec::sha256_file_bounded(bin_path, 64 * 1024 * 1024)
            .expect("digest /bin/echo");
        let pin = aiagent_device_exec::PinnedExecutable::new(bin_path.to_path_buf(), digest);
        let t_proc = Instant::now();
        for _ in 0..10 {
            let spec = ProcessSpec {
                executable: pin.clone(),
                args: vec!["ok".into()],
                cwd: fence.root().to_path_buf(),
                env_allowlist: vec![],
                timeout: Duration::from_secs(5),
                max_stdout_bytes: 4096,
                max_stderr_bytes: 4096,
                include_windows_system_root: false,
                cancel: None,
            };
            let out = ProcessRunner::run(&spec).expect("echo run");
            assert_eq!(out.exit_code, Some(0));
        }
        t_proc.elapsed().as_secs_f64() * 1000.0 / 10.0
    };
    #[cfg(not(unix))]
    let proc_avg_ms = 0.0f64;

    println!(
        "=== aiagent-device-exec Preliminary Benchmark ({}) ===",
        std::env::consts::OS
    );
    println!("cold_read_100x16KiB_ms={cold_read_ms:.2}");
    println!("warm_read_100x16KiB_ms={warm_read_ms:.2}");
    println!(
        "cache_entries={} cache_used_bytes={} hits={} misses={}",
        cache_stats.entries, cache_stats.total_bytes, cache_stats.hits, cache_stats.misses
    );
    println!("search_100_files_ms={search_ms:.2}");
    println!("batch_16x_seq_ms={seq_batch_ms:.2}");
    println!("batch_16x_par4_ms={par_batch_ms:.2}");
    println!("process_runner_echo_avg_ms={proc_avg_ms:.2}");
}
