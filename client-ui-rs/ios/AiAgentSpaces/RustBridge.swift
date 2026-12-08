import Foundation
import Combine

#if canImport(ClientAppIosFFI)
import ClientAppIosFFI
#endif

/// Thin C-FFI wrapper around `libclient_app_ios.a` (`aiagent_ios_*`) and `IosTransportAdapter`.
///
/// Architecture invariants:
/// - Executes all FFI calls on a dedicated serial background queue so the main thread is never blocked.
/// - Connects Rust's `AppleUrlSessionTransportQueue` to `IosTransportAdapter` (`URLSession`)
///   without holding any business state in Swift.
/// - Cancels all in-flight `URLSessionTask` instances immediately on `.background`, `logout`,
///   origin switch, and `deinit`.
@MainActor
final class RustSessionBridge: ObservableObject {
    @Published private(set) var currentOrigin: String
    @Published private(set) var isAuthenticated: Bool = false
    @Published private(set) var reauthRequired: Bool = false
    @Published private(set) var isVerifyingSession: Bool = false
    @Published private(set) var shellRevision: UInt64 = 0
    @Published private(set) var lastError: String?

    private let workerQueue = DispatchQueue(
        label: "com.aiagent.spaces.rust-worker",
        qos: .userInitiated
    )
    private var pollTimer: Timer?
    private var transportAdapter: IosTransportAdapter?
    private var pendingAuthCompletion: ((Bool) -> Void)?

    #if canImport(ClientAppIosFFI)
    private var sessionHandle: OpaquePointer?
    #endif

    init(baseURL: String) {
        self.currentOrigin = KeychainSecretStore.normalizeStrictHTTPSOrigin(baseURL) ?? baseURL

        self.transportAdapter = IosTransportAdapter(
            onSubmitResponse: { [weak self] responseJSON in
                self?.submitTransportResponseJSON(responseJSON)
            },
            onSubmitSseEvent: { [weak self] sseEventJSON in
                self?.submitSseEventJSON(sseEventJSON)
            }
        )

        #if canImport(ClientAppIosFFI)
        self.sessionHandle = self.currentOrigin.withCString { cURL in
            aiagent_ios_create_session(cURL)
        }
        if self.sessionHandle == nil {
            self.lastError = "Rejected non-HTTPS or invalid backend base URL"
        }
        #else
        self.lastError = "ClientAppIosFFI XCFramework not linked in this build configuration"
        #endif
    }

    deinit {
        pollTimer?.invalidate()
        transportAdapter?.cancelAll(reason: "bridge_deinit")
        #if canImport(ClientAppIosFFI)
        if let handle = sessionHandle {
            aiagent_ios_destroy_session(handle)
            sessionHandle = nil
        }
        #endif
    }

    /// Starts periodic non-blocking polling of `aiagent_ios_poll_events_json` while foregrounded.
    func startEventPolling() {
        stopEventPolling()
        pollTimer = Timer.scheduledTimer(withTimeInterval: 0.25, repeats: true) { [weak self] _ in
            Task { @MainActor in
                self?.pollEventsAsync()
            }
        }
    }

    /// Stops foreground event polling (invoked on `.background`).
    func stopEventPolling() {
        pollTimer?.invalidate()
        pollTimer = nil
    }

    /// Switches to a new validated HTTPS backend origin, destroying the old Rust session and
    /// cancelling all in-flight `URLSessionTask` instances immediately.
    func switchBackendOrigin(to newOrigin: String, completion: ((Bool) -> Void)? = nil) {
        guard let normalized = KeychainSecretStore.normalizeStrictHTTPSOrigin(newOrigin) else {
            self.lastError = "Invalid HTTPS origin"
            completion?(false)
            return
        }
        transportAdapter?.cancelAll(reason: "origin_switch")
        self.isAuthenticated = false
        self.reauthRequired = false
        self.isVerifyingSession = false
        self.lastError = nil
        self.currentOrigin = normalized

        #if canImport(ClientAppIosFFI)
        let oldHandle = self.sessionHandle
        self.sessionHandle = nil
        workerQueue.async { [weak self] in
            if let oldHandle {
                aiagent_ios_destroy_session(oldHandle)
            }
            let newHandle = normalized.withCString { cURL in
                aiagent_ios_create_session(cURL)
            }
            Task { @MainActor [weak self] in
                guard let self else {
                    if let newHandle {
                        aiagent_ios_destroy_session(newHandle)
                    }
                    completion?(false)
                    return
                }
                self.sessionHandle = newHandle
                if newHandle == nil {
                    self.lastError = "Rejected non-HTTPS or invalid backend base URL"
                }
                self.shellRevision &+= 1
                completion?(newHandle != nil)
            }
        }
        #else
        completion?(true)
        #endif
    }

    /// Authenticates via real backend `POST /v1/auth/session` through Rust + `IosTransportAdapter`.
    func loginWithToken(_ token: String, completion: ((Bool) -> Void)? = nil) {
        let trimmed = token.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty else {
            self.lastError = "Access token cannot be empty"
            completion?(false)
            return
        }
        self.isVerifyingSession = true
        self.lastError = nil
        self.pendingAuthCompletion = completion

        let obj: [String: Any] = [
            "type": "login_with_token",
            "token": trimmed,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: data, encoding: .utf8) else {
            self.isVerifyingSession = false
            self.lastError = "Failed to encode login action"
            completion?(false)
            return
        }
        dispatchJSONAsync(json) { [weak self] resp in
            guard let self else { return }
            if resp == nil {
                self.isVerifyingSession = false
                if self.lastError == nil {
                    self.lastError = "Session bridge is not ready; please retry"
                }
                let cb = self.pendingAuthCompletion
                self.pendingAuthCompletion = nil
                cb?(false)
            }
        }
    }

    /// Dispatches a JSON-encoded `IosAction` into Rust on the background queue and triggers
    /// `IosTransportAdapter` to execute any newly queued HTTP/SSE requests.
    func dispatchJSONAsync(_ actionJSON: String, completion: ((String?) -> Void)? = nil) {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else {
            completion?(nil)
            return
        }
        workerQueue.async { [weak self] in
            let response: String? = actionJSON.withCString { cJSON in
                guard let rawPtr = aiagent_ios_dispatch_json(handle, cJSON) else {
                    return nil
                }
                defer { aiagent_ios_free_string(rawPtr) }
                return String(cString: rawPtr)
            }
            self?.drainTransportRequestsOnWorkerQueue(handle: handle)
            Task { @MainActor [weak self] in
                if let resp = response {
                    self?.updatePublishedFlags(fromJSON: resp)
                    self?.shellRevision &+= 1
                }
                completion?(response)
            }
        }
        #else
        completion?(nil)
        #endif
    }

    /// Verifies Keychain-stored credentials against real backend `GET /v1/auth/session` via Rust.
    ///
    /// Never clears `reauthRequired` locally; waits for server `200 OK` confirmation via Rust.
    func verifySessionWithServer(
        bearerToken: String?,
        csrfToken: String?,
        completion: ((Bool) -> Void)? = nil
    ) {
        guard let token = bearerToken, !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            self.reauthRequired = true
            self.isAuthenticated = false
            self.lastError = "No Keychain credentials available for server verification"
            self.shellRevision &+= 1
            completion?(false)
            return
        }

        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else {
            completion?(false)
            return
        }
        self.isVerifyingSession = true
        self.lastError = nil
        self.pendingAuthCompletion = completion

        workerQueue.async { [weak self] in
            let dispatchResp: String? = token.withCString { cToken in
                if let csrf = csrfToken, !csrf.isEmpty {
                    return csrf.withCString { cCsrf in
                        guard let ptr = aiagent_ios_verify_session(handle, cToken, cCsrf) else { return nil }
                        defer { aiagent_ios_free_string(ptr) }
                        return String(cString: ptr)
                    }
                } else {
                    guard let ptr = aiagent_ios_verify_session(handle, cToken, nil) else { return nil }
                    defer { aiagent_ios_free_string(ptr) }
                    return String(cString: ptr)
                }
            }
            self?.drainTransportRequestsOnWorkerQueue(handle: handle)
            Task { @MainActor [weak self] in
                if let resp = dispatchResp {
                    self?.updatePublishedFlags(fromJSON: resp)
                }
            }
        }
        #else
        self.reauthRequired = true
        self.isAuthenticated = false
        self.lastError = "ClientAppIosFFI XCFramework not linked"
        completion?(false)
        #endif
    }

    /// Logs out: sends `DELETE /v1/auth/session`, cancels all `URLSessionTask`s, purges origin
    /// Keychain credentials, and purges Rust session scope.
    func logoutAndPurge(keychainStore: KeychainSecretStore, reason: String = "user_logout") {
        let originToPurge = self.currentOrigin
        try? keychainStore.purgeOrigin(originToPurge)
        self.isAuthenticated = false
        self.reauthRequired = true
        self.isVerifyingSession = false
        self.lastError = nil
        self.pendingAuthCompletion = nil

        let obj: [String: Any] = [
            "type": "logout_and_purge",
            "reason": reason,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: obj),
           let json = String(data: data, encoding: .utf8) {
            dispatchJSONAsync(json) { [weak self] _ in
                self?.transportAdapter?.cancelAll(reason: "logout")
            }
        } else {
            transportAdapter?.cancelAll(reason: "logout")
        }
    }

    /// Polls pending backend events on the background queue and refreshes WebView if any arrived.
    func pollEventsAsync() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return }
        workerQueue.async { [weak self] in
            self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle)
        }
        #endif
    }

    /// Renders the zero-React Rust-authored HTML shell document for `aiagent-app://`.
    func renderShellHTML() -> String {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_render_shell_html(handle) else {
            return "<!DOCTYPE html><html><body><p>Session unavailable.</p></body></html>"
        }
        defer { aiagent_ios_free_string(rawPtr) }
        return String(cString: rawPtr)
        #else
        return "<!DOCTYPE html><html><body><p>ClientAppIosFFI not linked.</p></body></html>"
        #endif
    }

    /// Invoked on `.background`: immediately cancels all `URLSessionTask`s, cancels Rust SSE,
    /// disconnects Observe WS, and wipes Observe frame buffer.
    func handleBackgroundTransition() {
        stopEventPolling()
        transportAdapter?.cancelAll(reason: "app_background")
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_on_background(handle) else { return }
        defer { aiagent_ios_free_string(rawPtr) }
        let report = String(cString: rawPtr)
        updatePublishedFlags(fromJSON: report)
        shellRevision &+= 1
        #endif
    }

    /// Invoked on `.active`: keeps streams fail-closed and flags server re-verification required.
    func handleResumeTransition() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_on_resume(handle) else { return }
        defer { aiagent_ios_free_string(rawPtr) }
        let report = String(cString: rawPtr)
        updatePublishedFlags(fromJSON: report)
        shellRevision &+= 1
        #endif
        startEventPolling()
    }

    /// Reports UIKit/SwiftUI safe area insets to the Rust shell renderer.
    func updateSafeAreaInsets(top: Int, bottom: Int, left: Int, right: Int) {
        let payload = """
        {"type":"set_safe_area_insets","top_pt":\(max(0, top)),"bottom_pt":\(max(0, bottom)),"left_pt":\(max(0, left)),"right_pt":\(max(0, right))}
        """
        dispatchJSONAsync(payload)
    }

    /// Reports a file picked via `UIDocumentPickerViewController` to Rust.
    func attachPickedFile(localId: String, filename: String, mimeType: String, sizeBytes: UInt64) {
        let obj: [String: Any] = [
            "type": "attach_file",
            "local_id": localId,
            "filename": filename,
            "mime_type": mimeType,
            "size_bytes": sizeBytes,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: obj),
           let json = String(data: data, encoding: .utf8) {
            dispatchJSONAsync(json)
        }
    }

    // MARK: - Transport Queue Bridge (called from IosTransportAdapter background queue)

    private nonisolated func submitTransportResponseJSON(_ responseJSON: String) {
        #if canImport(ClientAppIosFFI)
        Task { @MainActor [weak self] in
            guard let self, let handle = self.sessionHandle else { return }
            self.workerQueue.async { [weak self] in
                responseJSON.withCString { cResp in
                    if let ptr = aiagent_ios_submit_transport_response_json(handle, cResp) {
                        aiagent_ios_free_string(ptr)
                    }
                }
                self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle)
            }
        }
        #endif
    }

    private nonisolated func submitSseEventJSON(_ sseEventJSON: String) {
        #if canImport(ClientAppIosFFI)
        Task { @MainActor [weak self] in
            guard let self, let handle = self.sessionHandle else { return }
            self.workerQueue.async { [weak self] in
                sseEventJSON.withCString { cEvt in
                    if let ptr = aiagent_ios_submit_sse_event_json(handle, cEvt) {
                        aiagent_ios_free_string(ptr)
                    }
                }
                self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle)
            }
        }
        #endif
    }

    #if canImport(ClientAppIosFFI)
    private nonisolated func drainTransportRequestsOnWorkerQueue(handle: OpaquePointer) {
        guard let ptr = aiagent_ios_poll_transport_requests_json(handle) else { return }
        defer { aiagent_ios_free_string(ptr) }
        let json = String(cString: ptr)
        Task { @MainActor [weak self] in
            self?.transportAdapter?.handlePolledRequestsJSON(json)
        }
    }

    private nonisolated func pollEventsAndDrainTransportOnWorkerQueue(handle: OpaquePointer) {
        guard let ptr = aiagent_ios_poll_events_json(handle) else { return }
        defer { aiagent_ios_free_string(ptr) }
        let json = String(cString: ptr)
        drainTransportRequestsOnWorkerQueue(handle: handle)

        Task { @MainActor [weak self] in
            guard let self else { return }
            self.updatePublishedFlags(fromJSON: json)
            if let data = json.data(using: .utf8),
               let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let count = dict["event_count"] as? Int,
               count > 0 {
                self.shellRevision &+= 1
            }
        }
    }
    #endif

    private func updatePublishedFlags(fromJSON json: String) {
        guard let data = json.data(using: .utf8),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return
        }

        if let reauth = dict["reauth_required"] as? Bool {
            self.reauthRequired = reauth
        } else if let state = dict["state"] as? [String: Any] {
            if let reauth = state["reauth_required"] as? Bool {
                self.reauthRequired = reauth
            }
            if let authStatus = state["auth_status"] as? String {
                let authed = (authStatus == "authenticated" || authStatus == "Authenticated")
                self.isAuthenticated = authed && !self.reauthRequired
            } else if let authDict = state["auth_status"] as? [String: Any] {
                self.isAuthenticated = false
                if let failed = authDict["failed"] as? [String: Any],
                   let reason = failed["reason"] as? String {
                    self.lastError = reason
                } else if let needs = authDict["needs_reauth"] as? [String: Any],
                          let reason = needs["reason"] as? String {
                    self.lastError = reason
                }
            }
        }

        if let events = dict["events"] as? [[String: Any]] {
            for ev in events {
                guard let kind = ev["kind"] as? String else { continue }
                if kind == "session_verified" {
                    self.isVerifyingSession = false
                    self.isAuthenticated = true
                    self.reauthRequired = false
                    self.lastError = nil
                    let cb = self.pendingAuthCompletion
                    self.pendingAuthCompletion = nil
                    cb?(true)
                    // Load workspace automatically once server verification succeeds.
                    self.dispatchJSONAsync(#"{"type":"load_workspace"}"#)
                } else if kind == "session_verification_failed" {
                    self.isVerifyingSession = false
                    self.isAuthenticated = false
                    self.reauthRequired = true
                    if let detail = ev["detail"] as? String, !detail.isEmpty {
                        self.lastError = "Authentication failed (\(detail))"
                    } else {
                        self.lastError = "Authentication failed"
                    }
                    let cb = self.pendingAuthCompletion
                    self.pendingAuthCompletion = nil
                    cb?(false)
                } else if kind == "logged_out" {
                    self.isVerifyingSession = false
                    self.isAuthenticated = false
                    self.reauthRequired = true
                }
            }
        }

        if let err = dict["error"] as? String, !err.isEmpty {
            self.lastError = err
        }
    }
}
