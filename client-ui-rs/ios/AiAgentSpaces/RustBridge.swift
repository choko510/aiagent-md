import Foundation
import Combine

#if canImport(ClientAppIosFFI)
import ClientAppIosFFI
#endif

/// Thin C-FFI wrapper around `libclient_app_ios.a` (`aiagent_ios_*`).
///
/// Executes all FFI and background transport worker calls on a dedicated serial
/// background queue so the main thread is never blocked on network I/O, and updates
/// published SwiftUI state on `@MainActor` only after real server responses arrive.
@MainActor
final class RustSessionBridge: ObservableObject {
    @Published private(set) var reauthRequired: Bool = false
    @Published private(set) var isVerifyingSession: Bool = false
    @Published private(set) var shellRevision: UInt64 = 0
    @Published private(set) var lastError: String?

    private let workerQueue = DispatchQueue(
        label: "com.aiagent.spaces.rust-worker",
        qos: .userInitiated
    )
    private var pollTimer: Timer?

    #if canImport(ClientAppIosFFI)
    private var sessionHandle: OpaquePointer?
    #endif

    init(baseURL: String) {
        #if canImport(ClientAppIosFFI)
        self.sessionHandle = baseURL.withCString { cURL in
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

    /// Dispatches a JSON-encoded `IosAction` into Rust on the background queue and updates UI state on `@MainActor`.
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
    /// Never clears `reauthRequired` locally; waits for server `200 OK` confirmation via `aiagent_ios_poll_events_json`.
    func verifySessionWithServer(bearerToken: String?, csrfToken: String?) {
        guard let token = bearerToken, !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty else {
            self.reauthRequired = true
            self.lastError = "No Keychain credentials available for server verification"
            self.shellRevision &+= 1
            return
        }

        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return }
        self.isVerifyingSession = true
        self.lastError = nil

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

            // Poll background worker for server response without blocking the main thread.
            var finalPoll: String? = dispatchResp
            let deadline = Date().addingTimeInterval(5.0)
            while Date() < deadline {
                Thread.sleep(forTimeInterval: 0.05)
                if let ptr = aiagent_ios_poll_events_json(handle) {
                    let json = String(cString: ptr)
                    aiagent_ios_free_string(ptr)
                    finalPoll = json
                    if json.contains("session_verified") || json.contains("session_verification_failed") {
                        break
                    }
                }
            }

            Task { @MainActor [weak self] in
                guard let self else { return }
                self.isVerifyingSession = false
                if let json = finalPoll {
                    self.updatePublishedFlags(fromJSON: json)
                }
                self.shellRevision &+= 1
            }
        }
        #else
        self.reauthRequired = true
        self.lastError = "ClientAppIosFFI XCFramework not linked"
        #endif
    }

    /// Polls pending backend events on the background queue and refreshes WebView if any arrived.
    func pollEventsAsync() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return }
        workerQueue.async { [weak self] in
            guard let ptr = aiagent_ios_poll_events_json(handle) else { return }
            defer { aiagent_ios_free_string(ptr) }
            let json = String(cString: ptr)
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

    /// Invoked on `.background`: cancels SSE, disconnects Observe WS, and wipes Observe frame buffer.
    func handleBackgroundTransition() {
        stopEventPolling()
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

    private func updatePublishedFlags(fromJSON json: String) {
        guard let data = json.data(using: .utf8),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return
        }
        if let reauth = dict["reauth_required"] as? Bool {
            self.reauthRequired = reauth
        } else if let state = dict["state"] as? [String: Any],
                  let reauth = state["reauth_required"] as? Bool {
            self.reauthRequired = reauth
        }
        if let err = dict["error"] as? String, !err.isEmpty {
            self.lastError = err
        }
    }
}
