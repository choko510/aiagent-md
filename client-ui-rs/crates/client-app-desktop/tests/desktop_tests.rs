use client_app_desktop::cli::CliConfig;
use client_app_desktop::fonts::LoadedFontInfo;
use client_app_desktop::state::{CenterView, DesktopAppState, FrameTelemetry};
use client_theme::{SafeStartController, SafeStartSource, builtin_light};
use egui::RawInput;
use serde_json::json;
use std::fs;
use std::path::PathBuf;
use std::time::{SystemTime, UNIX_EPOCH};

fn temp_state_dir(tag: &str) -> PathBuf {
    let nanos = SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .unwrap()
        .as_nanos();
    let dir = std::env::temp_dir().join(format!(
        "client-app-desktop-test-{tag}-{}-{nanos}",
        std::process::id()
    ));
    let _ = fs::create_dir_all(&dir);
    dir
}

fn run_headless_frame(ctx: &egui::Context, app: &mut DesktopAppState) -> (egui::FullOutput, FrameTelemetry) {
    let input = RawInput {
        screen_rect: Some(egui::Rect::from_min_size(
            egui::Pos2::ZERO,
            egui::vec2(1360.0, 860.0),
        )),
        ..Default::default()
    };
    let mut tel = FrameTelemetry::default();
    let full = ctx.run_ui(input, |ui| {
        tel = app.render_ui(ui);
    });
    (full, tel)
}

#[test]
fn desktop_safe_start_recovers_from_malformed_and_crashed_theme() {
    let theme_dir = temp_state_dir("safe-start");

    // 1. Seed a valid LKG (builtin.light)
    let ctrl = SafeStartController::new(&theme_dir);
    let light = builtin_light();
    ctrl.mark_startup_succeeded(&light).unwrap();

    // 2. Write a malformed requested theme file -> must quarantine and recover to LKG (builtin.light)
    let bad_theme_path = theme_dir.join("bad_theme.json");
    fs::write(
        &bad_theme_path,
        r#"{"schemaVersion":1,"id":"evil","colors":{"background":"javascript:alert(1)"}}"#,
    )
    .unwrap();

    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        theme_file: Some(bad_theme_path),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());
    assert_eq!(app.safe_start_outcome.source, SafeStartSource::LastKnownGood);
    assert_eq!(app.theme.id, "builtin.light");
    assert_eq!(app.safe_start_outcome.quarantined_themes.len(), 1);

    let (full, _tel) = run_headless_frame(&ctx, &mut app);
    full.drop_without_applying_deltas();
    app.mark_first_frame_succeeded();
    assert!(app.startup_marked);
    assert!(ctrl.read_attempt_marker().is_none());

    // 3. Simulate a crash on next launch (leftover pending startup_attempt.json)
    fs::write(
        theme_dir.join("startup_attempt.json"),
        r#"{"theme_id":"crashed.theme","manifest_sha256":"deadbeef","attempt_count":1,"pending":true}"#,
    )
    .unwrap();
    let app2 = DesktopAppState::new(&CliConfig {
        theme_dir: Some(theme_dir.clone()),
        ..Default::default()
    }, &ctx, LoadedFontInfo::default());
    assert!(app2.safe_start_outcome.recovered_from_crash);
    assert!(
        app2.safe_start_outcome
            .quarantined_themes
            .iter()
            .any(|q| q.manifest_sha256 == "deadbeef")
    );

    let _ = fs::remove_dir_all(&theme_dir);
}

#[test]
fn desktop_renders_experimental_badge_trusted_shell_and_read_only_surface() {
    let theme_dir = temp_state_dir("badge-surface");
    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());

    // Frame 1: Messages view with embedded Canonical IR surface
    let (full1, tel1) = run_headless_frame(&ctx, &mut app);
    assert!(!full1.shapes.is_empty());

    let exp_rect = tel1
        .shell
        .experimental_badge_rect
        .expect("EXPERIMENTAL badge must be rendered");
    assert!(exp_rect.width() > 50.0 && exp_rect.height() >= 18.0);

    let ro_rect = tel1
        .shell
        .read_only_notice_rect
        .expect("Read-only notice must be rendered");
    assert!(ro_rect.width() > 50.0 && ro_rect.height() >= 18.0);

    assert!(tel1.shell.shell_events.rendered_auth_rect.is_some());
    assert!(tel1.shell.shell_events.rendered_stop_rect.is_some());
    assert!(!tel1.rendered_surface_outputs.is_empty());
    assert!(!tel1.rendered_surface_outputs[0].rendered_fallback);
    full1.drop_without_applying_deltas();

    // Frame 2: Switch to dedicated IR Surface Preview tab
    app.center_view = CenterView::SurfacePreview;
    let (full2, tel2) = run_headless_frame(&ctx, &mut app);
    assert!(!full2.shapes.is_empty());
    let prev_out = tel2
        .preview_surface_output
        .expect("preview surface rendered");
    assert!(!prev_out.rendered_fallback);
    assert!(!prev_out.rendered_kinds.is_empty());
    full2.drop_without_applying_deltas();

    // Frame 3: Malformed uiSurface in message degrades gracefully to fallback
    app.center_view = CenterView::Messages;
    app.messages[0].ui_surface = Some(json!({
        "schemaVersion": 99,
        "catalog": "evil.v9",
        "fallbackText": "Safe fallback for malformed surface"
    }));
    let (full3, tel3) = run_headless_frame(&ctx, &mut app);
    assert!(
        tel3.rendered_surface_outputs
            .iter()
            .any(|o| o.rendered_fallback)
    );
    full3.drop_without_applying_deltas();

    let _ = fs::remove_dir_all(&theme_dir);
}

#[test]
fn desktop_virtualizes_10k_stress_messages_to_bounded_slice() {
    let theme_dir = temp_state_dir("virt-10k");
    let ctx = egui::Context::default();
    let cli = CliConfig {
        theme_dir: Some(theme_dir.clone()),
        fixture_count: Some(10_000),
        ..Default::default()
    };
    let mut app = DesktopAppState::new(&cli, &ctx, LoadedFontInfo::default());
    assert_eq!(app.messages.len(), 10_000);

    let (full, tel) = run_headless_frame(&ctx, &mut app);
    assert!(!full.shapes.is_empty());
    assert!(
        tel.visible_message_count > 0 && tel.visible_message_count <= 25,
        "expected bounded visible message slice, got {}",
        tel.visible_message_count
    );
    full.drop_without_applying_deltas();

    let _ = fs::remove_dir_all(&theme_dir);
}
