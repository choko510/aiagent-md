import SwiftUI

/// Entry point for the Rust-first Spaces V8 iOS application.
///
/// Thin OS lifecycle bridge only: delegates all state, layout, and security policy to
/// `client-app-ios` via C-FFI (`RustSessionBridge`) and observes `scenePhase` to enforce
/// immediate SSE/Observe disconnect + Observe frame wipe on `.background` and
/// re-authorization on `.active`.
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
                        onRequestReauth: handleReauthorization
                    )
                    .ignoresSafeArea(.container, edges: .all)

                    if bridge.reauthRequired {
                        VStack(spacing: 16) {
                            Text("Session Locked")
                                .font(.headline)
                            Text("Re-authorization is required after returning from background before reconnecting streams.")
                                .font(.subheadline)
                                .multilineTextAlignment(.center)
                                .foregroundColor(.secondary)
                            Button("Re-authorize") {
                                handleReauthorization()
                            }
                            .frame(minWidth: 44, minHeight: 44)
                            .buttonStyle(.borderedProminent)
                            .accessibilityLabel("Re-authorize session")
                        }
                        .padding(24)
                        .background(.ultraThinMaterial, in: RoundedRectangle(cornerRadius: 16))
                        .padding()
                    }
                }
            }
            .onChange(of: scenePhase) { newPhase in
                switch newPhase {
                case .background:
                    bridge.handleBackgroundTransition()
                case .active:
                    bridge.handleResumeTransition()
                case .inactive:
                    break
                @unknown default:
                    break
                }
            }
        }
    }

    private func handleReauthorization() {
        // Verify credential presence in iOS Keychain (never UserDefaults).
        let hasCredential = (try? keychainStore.readSecret(key: KeychainSecretStore.sessionTokenKey)) != nil
        if hasCredential || bridge.allowForegroundReauthAck {
            bridge.acknowledgeReauthorization()
        }
    }
}
