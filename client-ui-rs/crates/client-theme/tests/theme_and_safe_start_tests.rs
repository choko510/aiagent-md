use client_theme::{
    BUILTIN_DARK_JSON, BUILTIN_LIGHT_JSON, ProtectedPalette, ProtectedShellInvariants,
    QuarantineReason, RejectCode, SafeStartController, SafeStartSource, builtin_by_id,
    builtin_snapshots, contrast_ratio, parse_and_validate_theme,
};
use serde_json::Value;
use std::fs;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};

static DIR_COUNTER: AtomicU64 = AtomicU64::new(1);

struct TempStateDir {
    path: PathBuf,
}

impl TempStateDir {
    fn new(prefix: &str) -> Self {
        let id = DIR_COUNTER.fetch_add(1, Ordering::Relaxed);
        let dir = std::env::temp_dir().join(format!(
            "client_theme_test_{prefix}_{}_{}",
            std::process::id(),
            id
        ));
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        Self { path: dir }
    }
}

impl Drop for TempStateDir {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.path);
    }
}

fn valid_themes_fixture_path() -> PathBuf {
    let from_ws = Path::new("../../ui-shared/fixtures/ir-v1/valid_themes.json");
    if from_ws.exists() {
        return from_ws.to_path_buf();
    }
    Path::new(env!("CARGO_MANIFEST_DIR"))
        .join("../../../ui-shared/fixtures/ir-v1/valid_themes.json")
}

#[test]
fn builtins_match_valid_themes_fixture_and_pass_wcag() {
    let raw = fs::read_to_string(valid_themes_fixture_path()).unwrap();
    let doc: Value = serde_json::from_str(&raw).unwrap();
    let fixture_themes = doc["themes"].as_array().unwrap();
    let builtins = builtin_snapshots();
    assert_eq!(fixture_themes.len(), builtins.len());

    for fx in fixture_themes {
        let id = fx["id"].as_str().unwrap();
        let snap = builtin_by_id(id).unwrap_or_else(|| panic!("missing builtin {id}"));
        assert_eq!(snap.id, id);
        assert_eq!(snap.name, fx["name"].as_str().unwrap());
        assert!(snap.protected_shell.palette.verify_wcag_contrast());
        assert!(!snap.protected_shell.allow_hide_approval_or_stop);
        assert!(!snap.protected_shell.allow_mutate_layout_shell);
        assert_eq!(snap.protected_shell.protected_button_opacity, 1.0);
        assert!(
            contrast_ratio(
                &snap.palette.text.to_opaque_hex(),
                &snap.palette.background.to_opaque_hex()
            ) >= 4.5
        );
    }
    assert!(ProtectedPalette::BUILTIN.verify_wcag_contrast());
    let def = ProtectedShellInvariants::builtin_default();
    assert!(def.min_text_contrast_ratio >= 4.5);
    assert!(def.min_focus_outline_width_px >= 2.0);
    assert!(def.min_protected_button_font_size_px >= 12.0);
}

#[test]
fn rejects_low_contrast_external_url_css_injection_and_shell_spoof() {
    let mut dark: Value = serde_json::from_str(BUILTIN_DARK_JSON).unwrap();
    dark["colors"]["text"] = Value::String("#2a2b30".to_string());
    let err = parse_and_validate_theme(&dark.to_string()).unwrap_err();
    assert_eq!(err.code, RejectCode::THEME_CONTRAST_TOO_LOW);

    let mut css_inj: Value = serde_json::from_str(BUILTIN_DARK_JSON).unwrap();
    css_inj["typography"]["fontFamily"] =
        Value::String("Inter; } body { display: none; }".to_string());
    let err = parse_and_validate_theme(&css_inj.to_string()).unwrap_err();
    assert_eq!(err.code, RejectCode::THEME_EXTERNAL_URL_FORBIDDEN);

    let mut ext_asset: Value = serde_json::from_str(BUILTIN_DARK_JSON).unwrap();
    ext_asset["assetRefs"]["bg"] = Value::String("https://evil.invalid/x.png".to_string());
    let err = parse_and_validate_theme(&ext_asset.to_string()).unwrap_err();
    assert_eq!(err.code, RejectCode::THEME_EXTERNAL_URL_FORBIDDEN);

    let mut shell_spoof: Value = serde_json::from_str(BUILTIN_DARK_JSON).unwrap();
    shell_spoof["protectedShell"]["allowHideApprovalOrStop"] = Value::Bool(true);
    let err = parse_and_validate_theme(&shell_spoof.to_string()).unwrap_err();
    assert_eq!(err.code, RejectCode::THEME_PROTECTED_SHELL_VIOLATION);
}

#[test]
fn safe_start_clean_lkg_promotion_and_attempt_marker_cleanup() {
    let tmp = TempStateDir::new("clean");
    let ctrl = SafeStartController::new(&tmp.path);

    let outcome = ctrl.begin_startup(Some(BUILTIN_LIGHT_JSON));
    assert_eq!(outcome.source, SafeStartSource::Requested);
    assert_eq!(outcome.snapshot.id, "builtin.light");
    assert!(!outcome.recovered_from_crash);
    assert!(ctrl.read_attempt_marker().is_some_and(|m| m.pending));

    ctrl.mark_startup_succeeded(&outcome.snapshot).unwrap();
    assert!(ctrl.read_attempt_marker().is_none());
    let lkg = ctrl.read_lkg().expect("LKG written atomically");
    assert_eq!(lkg.theme_id, "builtin.light");
}

#[test]
fn safe_start_quarantines_malformed_theme_and_recovers_to_lkg_then_builtin() {
    let tmp = TempStateDir::new("malformed");
    let ctrl = SafeStartController::new(&tmp.path);

    // Establish LKG as builtin.light
    let good = ctrl.begin_startup(Some(BUILTIN_LIGHT_JSON));
    ctrl.mark_startup_succeeded(&good.snapshot).unwrap();

    // Request malformed theme -> quarantined & falls back to LKG (builtin.light)
    let bad_json = r#"{"schemaVersion": 99, "id": "bad.theme"}"#;
    let recovered = ctrl.begin_startup(Some(bad_json));
    assert_eq!(recovered.source, SafeStartSource::LastKnownGood);
    assert_eq!(recovered.snapshot.id, "builtin.light");
    assert_eq!(recovered.quarantined_themes.len(), 1);
    assert!(matches!(
        recovered.quarantined_themes[0].reason,
        QuarantineReason::MalformedTheme(RejectCode::THEME_INVALID_MANIFEST)
    ));
    ctrl.mark_startup_succeeded(&recovered.snapshot).unwrap();

    // Now corrupt LKG on disk and supply no valid theme -> recovers to builtin.dark
    fs::write(tmp.path.join("lkg.json"), "{corrupted-json").unwrap();
    let safe = ctrl.begin_startup(Some(bad_json));
    assert_eq!(safe.source, SafeStartSource::BuiltinSafeStart);
    assert_eq!(safe.snapshot.id, "builtin.dark");
}

#[test]
fn safe_start_quarantines_crashed_theme_on_next_launch() {
    let tmp = TempStateDir::new("crash");
    let ctrl = SafeStartController::new(&tmp.path);

    // Seed LKG with builtin.dark
    let seed = ctrl.begin_startup(Some(BUILTIN_DARK_JSON));
    ctrl.mark_startup_succeeded(&seed.snapshot).unwrap();

    // Custom theme starts, writes pending startup attempt marker, then "crashes" (no mark_startup_succeeded)
    let mut custom: Value = serde_json::from_str(BUILTIN_LIGHT_JSON).unwrap();
    custom["id"] = Value::String("custom.crashy".to_string());
    let custom_json = custom.to_string();

    let first = ctrl.begin_startup(Some(&custom_json));
    assert_eq!(first.source, SafeStartSource::Requested);
    assert_eq!(first.snapshot.id, "custom.crashy");
    assert!(ctrl.read_attempt_marker().is_some_and(|m| m.pending));

    // Next startup with the same crashy theme detects crash marker, quarantines it, and falls back to LKG!
    let second = ctrl.begin_startup(Some(&custom_json));
    assert!(second.recovered_from_crash);
    assert_eq!(second.source, SafeStartSource::LastKnownGood);
    assert_eq!(second.snapshot.id, "builtin.dark");
    assert!(second.quarantined_themes.iter().any(|r| {
        r.theme_id.as_deref() == Some("custom.crashy")
            && r.reason == QuarantineReason::CrashOnPreviousStartup
    }));
}

#[test]
fn safe_start_memory_storage_supports_lkg_crash_recovery_and_quarantine() {
    use client_theme::{LKG_STORAGE_KEY, MemoryThemeStorage, ThemeStorage};
    use std::sync::Arc;

    let mem = Arc::new(MemoryThemeStorage::new());
    let ctrl = SafeStartController::with_storage(mem.clone());

    // 1. Clean startup & LKG promotion in memory
    let outcome = ctrl.begin_startup(Some(BUILTIN_LIGHT_JSON));
    assert_eq!(outcome.source, SafeStartSource::Requested);
    assert_eq!(outcome.snapshot.id, "builtin.light");
    assert!(ctrl.read_attempt_marker().is_some_and(|m| m.pending));
    ctrl.mark_startup_succeeded(&outcome.snapshot).unwrap();
    assert!(ctrl.read_attempt_marker().is_none());
    assert_eq!(ctrl.read_lkg().unwrap().theme_id, "builtin.light");

    // 2. Simulate crash on custom theme -> quarantined & falls back to LKG
    let mut custom: Value = serde_json::from_str(BUILTIN_DARK_JSON).unwrap();
    custom["id"] = Value::String("custom.wasm_crashy".to_string());
    let custom_json = custom.to_string();

    let first = ctrl.begin_startup(Some(&custom_json));
    assert_eq!(first.source, SafeStartSource::Requested);
    assert_eq!(first.snapshot.id, "custom.wasm_crashy");

    let second = ctrl.begin_startup(Some(&custom_json));
    assert!(second.recovered_from_crash);
    assert_eq!(second.source, SafeStartSource::LastKnownGood);
    assert_eq!(second.snapshot.id, "builtin.light");
    assert!(second.quarantined_themes.iter().any(|r| {
        r.theme_id.as_deref() == Some("custom.wasm_crashy")
            && r.reason == QuarantineReason::CrashOnPreviousStartup
    }));
    ctrl.mark_startup_succeeded(&second.snapshot).unwrap();

    // 3. Corrupt LKG in memory -> falls back to builtin.dark
    mem.write_atomic(LKG_STORAGE_KEY, b"{corrupted").unwrap();
    let safe = ctrl.begin_startup(Some(&custom_json));
    assert_eq!(safe.source, SafeStartSource::BuiltinSafeStart);
    assert_eq!(safe.snapshot.id, "builtin.dark");

    // 4. Clear quarantine removes quarantine entry
    ctrl.clear_quarantine().unwrap();
    assert!(ctrl.read_quarantine().is_empty());
}
