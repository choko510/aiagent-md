import SwiftUI

/// Entry point for the Rust-first Spaces V8 iOS application.
///
/// Thin OS lifecycle bridge only: delegates all state, layout, transport, and security policy to
/// `client-app-ios` via C-FFI (`RustSessionBridge`) and observes `scenePhase` to enforce
/// immediate SSE cancellation + Observe frame wipe on `.background` and real server
/// `GET /v1/auth/session` verification on `.active` using Keychain credentials.
@main
struct AiAgentSpacesApp: App {
    @Environment(\.scenePhase) private var scenePhase
    @StateObject private var bridge: RustSessionBridge
    private let keychainStore = KeychainSecretStore()

    init() {
        let configuredURL = (Bundle.main.object(forInfoDictionaryKey: "AiAgentBackendBaseURL") as? String)
            ?? "https://spaces.aiagent.example"
        _bridge = StateObject(wrappedValue: RustSessionBridge(baseURL: configuredURL))
    }

    var body: some Scene {
        WindowGroup {
            GeometryReader { proxy in
                ZStack {
                    SpacesWebView(
                        bridge: bridge,
                        safeAreaInsets: proxy.safeAreaInsets,
                        onRequestReauth: verifySessionFromKeychain
                    )
                    .ignoresSafeArea(.container, edges: .all)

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
                            }
                        }
                        .padding(24)
                        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 16))
                        .padding()
                    }
                }
            }
            .task {
                bridge.startEventPolling()
                verifySessionFromKeychain()
            }
            .onChange(of: scenePhase) { newPhase in
                switch newPhase {
                case .background:
                    bridge.handleBackgroundTransition()
                case .active:
                    bridge.handleResumeTransition()
                    verifySessionFromKeychain()
                case .inactive:
                    break
                @unknown default:
                    break
                }
            }
        }
    }

    private func verifySessionFromKeychain() {
        // Read credentials exclusively from iOS Keychain (never UserDefaults) and verify with server.
        let bearerToken = try? keychainStore.readSecret(key: KeychainSecretStore.sessionTokenKey)
        let csrfToken = try? keychainStore.readSecret(key: KeychainSecretStore.csrfTokenKey)
        bridge.verifySessionWithServer(bearerToken: bearerToken, csrfToken: csrfToken)
    }
}
