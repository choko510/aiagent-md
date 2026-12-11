import SwiftUI

/// Native SwiftUI authentication screen for fresh installs (empty Keychain), session expiry,
/// or switching backend origins.
///
/// Security invariants:
/// - Strict HTTPS-only backend URL validation (`http://`, `ws://`, userinfo, query/fragment rejected).
/// - Credentials are entered natively via `SecureField`, persisted exclusively in origin-scoped
///   iOS Keychain (`kSecAttrAccessibleWhenUnlockedThisDeviceOnly`), and NEVER exposed to WebView
///   DOM/JS, `UserDefaults`, or diagnostic logs.
/// - Changing backend origin purges the previous origin's Keychain credentials and Rust session scope
///   before connecting to the new origin.
struct NativeAuthView: View {
    @ObservedObject var bridge: RustSessionBridge
    let keychainStore: KeychainSecretStore
    let initialOrigin: String
    let onOriginChanged: (String) -> Void

    @State private var backendURLInput: String
    @State private var accessTokenInput: String = ""
    @State private var validationError: String?
    @State private var statusBanner: String?

    init(
        bridge: RustSessionBridge,
        keychainStore: KeychainSecretStore,
        initialOrigin: String,
        onOriginChanged: @escaping (String) -> Void
    ) {
        self.bridge = bridge
        self.keychainStore = keychainStore
        self.initialOrigin = initialOrigin
        self.onOriginChanged = onOriginChanged
        _backendURLInput = State(initialValue: initialOrigin)
    }

    var body: some View {
        NavigationStack {
            ScrollView {
                VStack(alignment: .leading, spacing: 20) {
                    VStack(alignment: .leading, spacing: 6) {
                        Text("Sign in to AiAgent Spaces")
                            .font(.title2.bold())
                        Text("Connect to an HTTPS backend origin. Credentials are stored strictly in this device's Keychain and never shared with WebView scripts.")
                            .font(.footnote)
                            .foregroundColor(.secondary)
                    }

                    VStack(alignment: .leading, spacing: 8) {
                        Text("Backend Origin (HTTPS only)")
                            .font(.subheadline.weight(.semibold))
                        TextField("https://spaces.example.com", text: $backendURLInput)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled(true)
                            .keyboardType(.URL)
                            .textFieldStyle(.roundedBorder)
                            .frame(minHeight: 44)
                            .accessibilityLabel("Backend HTTPS URL")

                        if isOriginModified {
                            Label(
                                "Changing backend origin will purge credentials and local state from the previous origin.",
                                systemImage: "exclamationmark.shield"
                            )
                            .font(.caption)
                            .foregroundColor(.orange)
                        }
                    }

                    VStack(alignment: .leading, spacing: 8) {
                        Text("Access Token")
                            .font(.subheadline.weight(.semibold))
                        SecureField("Enter session or API token", text: $accessTokenInput)
                            .textInputAutocapitalization(.never)
                            .autocorrectionDisabled(true)
                            .textFieldStyle(.roundedBorder)
                            .frame(minHeight: 44)
                            .accessibilityLabel("Access Token")
                    }

                    if let err = validationError ?? bridge.lastError {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "xmark.octagon.fill")
                                .foregroundColor(.red)
                            Text(err)
                                .font(.footnote)
                                .foregroundColor(.red)
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.red.opacity(0.1), in: RoundedRectangle(cornerRadius: 10))
                        .accessibilityElement(children: .combine)
                    }

                    if let status = statusBanner {
                        HStack(alignment: .top, spacing: 8) {
                            Image(systemName: "checkmark.shield.fill")
                                .foregroundColor(.green)
                            Text(status)
                                .font(.footnote)
                                .foregroundColor(.primary)
                        }
                        .padding(12)
                        .frame(maxWidth: .infinity, alignment: .leading)
                        .background(Color.green.opacity(0.1), in: RoundedRectangle(cornerRadius: 10))
                    }

                    if bridge.isVerifyingSession {
                        HStack(spacing: 12) {
                            ProgressView()
                            Text("Authenticating with server...")
                                .font(.subheadline)
                                .foregroundColor(.secondary)
                        }
                        .frame(maxWidth: .infinity, minHeight: 44)
                    } else {
                        VStack(spacing: 12) {
                            Button(action: handleSignIn) {
                                Text("Sign In")
                                    .fontWeight(.semibold)
                                    .frame(maxWidth: .infinity, minHeight: 44)
                            }
                            .buttonStyle(.borderedProminent)
                            .accessibilityLabel("Sign in to backend server")

                            Button(action: handleTestConnection) {
                                Text("Verify Existing Session / Test Connection")
                                    .frame(maxWidth: .infinity, minHeight: 44)
                            }
                            .buttonStyle(.bordered)
                            .accessibilityLabel("Verify connection against backend")

                            if bridge.lastError != nil || validationError != nil {
                                Button(action: handleSignIn) {
                                    Text("Retry")
                                        .frame(maxWidth: .infinity, minHeight: 44)
                                }
                                .buttonStyle(.bordered)
                                .accessibilityLabel("Retry authentication")
                            }
                        }
                    }
                }
                .padding(24)
            }
            .navigationTitle("AiAgent Spaces")
        }
    }

    private var isOriginModified: Bool {
        guard let normalized = KeychainSecretStore.normalizeStrictHTTPSOrigin(backendURLInput) else {
            return false
        }
        return normalized != bridge.currentOrigin
    }

    private func validateAndPrepareOrigin(completion: @escaping (String?) -> Void) {
        validationError = nil
        statusBanner = nil

        guard let normalized = KeychainSecretStore.normalizeStrictHTTPSOrigin(backendURLInput) else {
            validationError = "Invalid backend URL. Only strict https:// origins without query, fragment, or userinfo are allowed."
            completion(nil)
            return
        }

        if normalized != bridge.currentOrigin {
            // Purge old origin credentials and switch Rust session scope before dispatching auth.
            try? keychainStore.purgeOrigin(bridge.currentOrigin)
            try? keychainStore.storeActiveBackendOrigin(normalized)
            bridge.switchBackendOrigin(to: normalized) { ready in
                if ready {
                    completion(normalized)
                } else {
                    self.validationError = self.bridge.lastError ?? "Failed to initialize session for \(normalized)."
                    completion(nil)
                }
            }
        } else {
            completion(normalized)
        }
    }

    private func handleTestConnection() {
        let trimmedToken = accessTokenInput.trimmingCharacters(in: .whitespacesAndNewlines)
        validateAndPrepareOrigin { origin in
            guard let origin else { return }
            let stored = keychainStore.readSessionCredentials(origin: origin)
            let tokenToVerify = trimmedToken.isEmpty ? stored.bearerToken : trimmedToken

            guard let token = tokenToVerify, !token.isEmpty else {
                validationError = "Enter an access token to verify the connection."
                return
            }

            bridge.verifySessionWithServer(bearerToken: token, csrfToken: stored.csrfToken) { ok in
                if ok {
                    try? keychainStore.storeSessionCredentials(
                        origin: origin,
                        bearerToken: token,
                        csrfToken: stored.csrfToken
                    )
                    accessTokenInput = ""
                    statusBanner = "Verified HTTPS session for \(origin)."
                    onOriginChanged(origin)
                }
            }
        }
    }

    private func handleSignIn() {
        let trimmedToken = accessTokenInput.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmedToken.isEmpty else {
            validationError = "Access token is required to sign in."
            return
        }

        validateAndPrepareOrigin { origin in
            guard let origin else { return }
            bridge.loginWithToken(trimmedToken) { ok in
                if ok {
                    try? keychainStore.storeSessionCredentials(
                        origin: origin,
                        bearerToken: trimmedToken,
                        csrfToken: nil
                    )
                    accessTokenInput = ""
                    statusBanner = "Signed in to \(origin)."
                    onOriginChanged(origin)
                }
            }
        }
    }
}
