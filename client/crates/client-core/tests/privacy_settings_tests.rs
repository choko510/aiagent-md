use client_core::{
    PrimarySection, ProductWorkspaceState, SettingsSectionId, WorkspaceTab, parse_legacy_url_query,
};

#[test]
fn settings_privacy_section_is_reachable_via_workspace_state_and_url_queries() {
    let mut ws = ProductWorkspaceState::default();
    assert_eq!(ws.active_settings_section, SettingsSectionId::General);
    assert!(!ws.privacy_admin);

    let prev_gen = ws.active_request_generation;
    ws.open_privacy_settings();
    assert_eq!(ws.active_tab, WorkspaceTab::Settings);
    assert_eq!(ws.active_settings_section, SettingsSectionId::Privacy);
    assert!(ws.active_request_generation > prev_gen);

    ws.set_privacy_admin(true);
    assert!(ws.privacy_admin);

    // Purge must reset privacy admin privilege and active settings section (fail-closed).
    ws.purge();
    assert!(!ws.privacy_admin);
    assert_eq!(ws.active_settings_section, SettingsSectionId::General);

    // Deep-link URL query routing into Settings -> Privacy.
    let q1 = parse_legacy_url_query("?tab=settings&section=privacy");
    assert_eq!(q1.section, Some(PrimarySection::Console));
    assert_eq!(q1.workspace_tab, Some(WorkspaceTab::Settings));
    assert_eq!(q1.settings_section, Some(SettingsSectionId::Privacy));

    let q2 = parse_legacy_url_query("?tab=privacy");
    assert_eq!(q2.workspace_tab, Some(WorkspaceTab::Settings));
    assert_eq!(q2.settings_section, Some(SettingsSectionId::Privacy));

    let q3 = parse_legacy_url_query("?section=dsar");
    assert_eq!(q3.workspace_tab, Some(WorkspaceTab::Settings));
    assert_eq!(q3.settings_section, Some(SettingsSectionId::Privacy));
}
