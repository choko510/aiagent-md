//! Integration fixture binary for Cua stdio MCP child-process handshake,
//! schema verification, bounded IPC size, and Job Object timeout kill tests.

use aiagent_device_drivers::cua_driver::{
    CuaDriverError, CuaMcpSession, CuaPolicy, CuaTargetWindow, CuaTypedCall, MAX_CUA_IPC_BYTES,
};
use aiagent_device_drivers::project_adb::{sha256_file_bounded, PinnedBinary};
use serde_json::{json, Value};
use std::io::{BufRead, Write};
use std::time::Duration;

fn run_mock_cua_child(mode: &str) {
    let stdin = std::io::stdin();
    let mut stdout = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        let Ok(req) = serde_json::from_str::<Value>(&line) else {
            break;
        };
        let id = req.get("id").cloned().unwrap_or(json!(1));
        let method = req.get("method").and_then(Value::as_str).unwrap_or("");
        let resp = match method {
            "initialize" => {
                json!({"jsonrpc":"2.0","id":id,"result":{"protocolVersion":"2024-11-05"}})
            }
            "tools/list" => {
                if mode == "bad_tool" {
                    json!({"jsonrpc":"2.0","id":id,"result":{"tools":[{"name":"get_desktop_state","inputSchema":{"type":"object"}}]}})
                } else {
                    json!({"jsonrpc":"2.0","id":id,"result":{"tools":[{"name":"get_window_state","inputSchema":{"type":"object"}},{"name":"click","inputSchema":{"type":"object"}}]}})
                }
            }
            "tools/call" => {
                if mode == "oversized" {
                    json!({"jsonrpc":"2.0","id":id,"result":{"blob":"x".repeat(MAX_CUA_IPC_BYTES + 100)}})
                } else if mode == "hang" {
                    std::thread::sleep(Duration::from_secs(10));
                    json!({"jsonrpc":"2.0","id":id,"result":{}})
                } else {
                    json!({"jsonrpc":"2.0","id":id,"result":{"ok":true}})
                }
            }
            _ => json!({"jsonrpc":"2.0","id":id,"error":{"code":-32601,"message":"unknown"}}),
        };
        if writeln!(stdout, "{resp}").is_err() || stdout.flush().is_err() {
            break;
        }
    }
}

fn main() {
    let mut args = std::env::args().skip(1);
    if let Some(flag) = args.next() {
        if flag == "--mock-cua" {
            let mode = args.next().unwrap_or_else(|| "ok".into());
            run_mock_cua_child(&mode);
            return;
        }
    }

    let exe = std::env::current_exe().unwrap();
    let dir = tempfile::tempdir().unwrap();
    let copy_bin = dir.path().join(if cfg!(windows) {
        "cua-fixture.exe"
    } else {
        "cua-fixture"
    });
    std::fs::copy(&exe, &copy_bin).unwrap();
    let digest = sha256_file_bounded(&copy_bin, 256 * 1024 * 1024).unwrap();
    let pin = PinnedBinary {
        path: copy_bin,
        expected_sha256: digest,
    };

    // 1. Bad tool in tools/list fails closed as DriverIncompatible.
    assert!(matches!(
        CuaMcpSession::spawn_pinned(&pin, &["--mock-cua", "bad_tool"], Duration::from_secs(3),),
        Err(CuaDriverError::DriverIncompatible(_))
    ));

    // 2. Valid handshake + typed click call succeeds.
    let mut policy = CuaPolicy::default();
    policy.desktop_targets.allow_process("notepad.exe").unwrap();
    policy
        .desktop_targets
        .allow_window_generation("win32:10:1:2")
        .unwrap();
    let target = CuaTargetWindow {
        app_id: "notepad".into(),
        process_name: "notepad.exe".into(),
        window_generation: "win32:10:1:2".into(),
        browser_like: false,
        delivery_mode: "background".into(),
    };
    let mut ok_sess =
        CuaMcpSession::spawn_pinned(&pin, &["--mock-cua", "ok"], Duration::from_secs(3)).unwrap();
    let res = ok_sess
        .execute_typed(
            &policy,
            &target,
            &CuaTypedCall::Click {
                window_generation: "win32:10:1:2".into(),
                element_ref: "btn-1".into(),
            },
        )
        .unwrap();
    assert_eq!(res["ok"], json!(true));
    drop(ok_sess);

    // 3. Oversized IPC response is rejected cleanly.
    let mut oversize_sess =
        CuaMcpSession::spawn_pinned(&pin, &["--mock-cua", "oversized"], Duration::from_secs(3))
            .unwrap();
    assert!(matches!(
        oversize_sess.execute_typed(
            &policy,
            &target,
            &CuaTypedCall::Click {
                window_generation: "win32:10:1:2".into(),
                element_ref: "btn-1".into(),
            },
        ),
        Err(CuaDriverError::MessageTooLarge)
    ));
    drop(oversize_sess);

    // 4. Hung child exceeds deadline and is killed by ChildJobGuard / Win32 Job Object.
    let mut hang_sess =
        CuaMcpSession::spawn_pinned(&pin, &["--mock-cua", "hang"], Duration::from_millis(80))
            .unwrap();
    assert!(matches!(
        hang_sess.execute_typed(
            &policy,
            &target,
            &CuaTypedCall::Click {
                window_generation: "win32:10:1:2".into(),
                element_ref: "btn-1".into(),
            },
        ),
        Err(CuaDriverError::Timeout)
    ));
}
