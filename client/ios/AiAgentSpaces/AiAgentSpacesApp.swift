import SwiftUI

/// Entry point for the Rust-first Spaces V8 iOS application.
///
/// Thin OS lifecycle & native authentication bridge only:
/// - Delegates all state, layout, transport, and security policy to `client-app-ios` via C-FFI
///   (`RustSessionBridge` + `IosTransportAdapter`).
/// - Presents `NativeAuthView` on fresh install (no Keychain credentials for the active origin)
///   or after logout, ensuring credentials never touch WebView DOM/JS or `UserDefaults`.
/// - Observes `scenePhase` to enforce immediate `URLSessionTask` + SSE cancellation and Observe
///   frame wipe on `.background`, and real server `GET /v1/auth/session` verification on `.active`.
@main
struct AiAgentSpacesApp: App {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var bridge: RustSessionBridge
    private let keychainStore: KeychainSecretStore
    @State private var activeOrigin: String
    @State private var showingOriginSwitcher: Bool = false

    init() {
        let store = KeychainSecretStore()
        self.keychainStore = store
        let defaultURL = (Bundle.main.object(forInfoDictionaryKey: "AiAgentBackendBaseURL") as? String)
            ?? "https://spaces.aiagent.example"
        let resolvedOrigin = store.readActiveBackendOrigin()
            ?? KeychainSecretStore.normalizeStrictHTTPSOrigin(defaultURL)
            ?? defaultURL
        _activeOrigin = State(initialValue: resolvedOrigin)
        let createdBridge = RustSessionBridge(baseURL: resolvedOrigin)
        createdBridge.onUnauthorizedPurgeKeychain = { origin in
            try? store.purgeOrigin(origin)
        }
        _bridge = StateObject(wrappedValue: createdBridge)
    }

    var body: some Scene {
        WindowGroup {
            Group {
                if !bridge.isAuthenticated && !hasStoredCredentialsForActiveOrigin {
                    NativeAuthView(
                        bridge: bridge,
                        keychainStore: keychainStore,
                        initialOrigin: activeOrigin,
                        onOriginChanged: { newOrigin in
                            activeOrigin = newOrigin
                        }
                    )
                } else {
                    GeometryReader { proxy in
                        ZStack(alignment: .topTrailing) {
                            SpacesWebView(
                                bridge: bridge,
                                safeAreaInsets: proxy.safeAreaInsets,
                                onRequestReauth: verifySessionFromKeychain
                            )
                            .ignoresSafeArea(.container, edges: .all)

                            // Compact native session menu (Logout / Switch Origin) kept outside WebView JS.
                            Menu {
                                Button("Switch Backend Server") {
                                    showingOriginSwitcher = true
                                }
                                Button("Sign Out", role: .destructive) {
                                    bridge.logoutAndPurge(keychainStore: keychainStore)
                                }
                            } label: {
                                Image(systemName: "person.crop.circle.badge.checkmark")
                                    .font(.title3)
                                    .frame(minWidth: 44, minHeight: 44)
                                    .background(.ultraThinMaterial, in: Circle())
                            }
                            .padding(.top, max(8, proxy.safeAreaInsets.top))
                            .padding(.trailing, 12)
                            .accessibilityLabel("Account and server menu")

                            if bridge.reauthRequired {
                                VStack(spacing: 16) {
                                    Text("Session Verification Required")
                                        .font(.headline)
                                    Text("Verifying your session with the server before reconnecting live streams.")
                                        .font(.subheadline)
                                        .multilineTextAlignment(.center)
                                        .foregroundColor(.secondary)
                                    if bridge.isVerifyingSession {
                                        ProgressView()
                                    } else {
                                        Button("Verify & Reconnect") {
                                            verifySessionFromKeychain()
                                        }
                                        .frame(minWidth: 44, minHeight: 44)
                                        .buttonStyle(.borderedProminent)
                                        .accessibilityLabel("Verify session with server")

                                        Button("Sign In with Another Token / Server") {
                                            showingOriginSwitcher = true
                                        }
                                        .frame(minWidth: 44, minHeight: 44)
                                        .buttonStyle(.bordered)
                                    }
                                }
                                .padding(24)
                                .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 16))
                                .padding()
                                .frame(maxWidth: .infinity, maxHeight: .infinity)
                            }
                        }
                    }
                }
            }
            .sheet(isPresented: $showingOriginSwitcher) {
                NativeAuthView(
                    bridge: bridge,
                    keychainStore: keychainStore,
                    initialOrigin: activeOrigin,
                    onOriginChanged: { newOrigin in
                        activeOrigin = newOrigin
                        showingOriginSwitcher = false
                    }
                )
            }
            .task {
                bridge.startEventPolling()
                if hasStoredCredentialsForActiveOrigin {
                    verifySessionFromKeychain()
                }
            }
            .onChange(of: scenePhase) { newPhase in
                switch newPhase {
                case .background:
                    bridge.handleBackgroundTransition()
                case .active:
                    bridge.handleResumeTransition()
                    if hasStoredCredentialsForActiveOrigin {
                        verifySessionFromKeychain()
                    }
                case .inactive:
                    break
                @unknown default:
                    break
                }
            }
        }
    }

    private var hasStoredCredentialsForActiveOrigin: Bool {
        keychainStore.readSessionCredentials(origin: activeOrigin).hasCredentials
    }

    private func verifySessionFromKeychain() {
        // Read origin-scoped credentials exclusively from iOS Keychain (never UserDefaults).
        let creds = keychainStore.readSessionCredentials(origin: activeOrigin)
        guard creds.hasCredentials else {
            return
        }
        bridge.verifySessionWithServer(bearerToken: creds.bearerToken, csrfToken: creds.csrfToken)
    }
}
