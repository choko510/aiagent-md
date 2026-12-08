import Foundation
import Combine

#if canImport(ClientAppIosFFI)
import ClientAppIosFFI
#endif

/// Thin C-FFI wrapper around `libclient_app_ios.a` (`aiagent_ios_*`).
///
/// Guarantees deterministic memory cleanup via `aiagent_ios_free_string` for every
/// string returned from Rust and `aiagent_ios_destroy_session` on `deinit`.
@MainActor
final class RustSessionBridge: ObservableObject {
    @Published private(set) var reauthRequired: Bool = false
    @Published private(set) var shellRevision: UInt64 = 0
    @Published private(set) var lastError: String?

    /// Fail-closed in Release: Keychain credential verification is strictly required.
    #if DEBUG
    let allowForegroundReauthAck: Bool = false
    #else
    let allowForegroundReauthAck: Bool = false
    #endif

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
        #if canImport(ClientAppIosFFI)
        if let handle = sessionHandle {
            aiagent_ios_destroy_session(handle)
            sessionHandle = nil
        }
        #endif
    }

    /// Dispatches a JSON-encoded `IosAction` into the Rust core and returns the raw JSON response.
    @discardableResult
    func dispatchJSON(_ actionJSON: String) -> String? {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return nil }
        let rawPtr = actionJSON.withCString { cJSON in
            aiagent_ios_dispatch_json(handle, cJSON)
        }
        guard let ptr = rawPtr else { return nil }
        defer { aiagent_ios_free_string(ptr) }
        let response = String(cString: ptr)
        updatePublishedFlags(fromJSON: response)
        shellRevision &+= 1
        return response
        #else
        return nil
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

    /// Invoked on `.background`: disconnects SSE & Observe WS and wipes Observe frame buffer.
    func handleBackgroundTransition() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_on_background(handle) else { return }
        defer { aiagent_ios_free_string(rawPtr) }
        let report = String(cString: rawPtr)
        updatePublishedFlags(fromJSON: report)
        shellRevision &+= 1
        #endif
    }

    /// Invoked on `.active`: keeps streams fail-closed and flags re-authorization required.
    func handleResumeTransition() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_on_resume(handle) else { return }
        defer { aiagent_ios_free_string(rawPtr) }
        let report = String(cString: rawPtr)
        updatePublishedFlags(fromJSON: report)
        shellRevision &+= 1
        #endif
    }

    /// Clears the re-authorization gate in Rust after Keychain verification completes.
    func acknowledgeReauthorization() {
        _ = dispatchJSON(#"{"type":"acknowledge_reauth"}"#)
    }

    /// Reports UIKit/SwiftUI safe area insets to the Rust shell renderer.
    func updateSafeAreaInsets(top: Int, bottom: Int, left: Int, right: Int) {
        let payload = """
        {"type":"set_safe_area_insets","top_pt":\(max(0, top)),"bottom_pt":\(max(0, bottom)),"left_pt":\(max(0, left)),"right_pt":\(max(0, right))}
        """
        _ = dispatchJSON(payload)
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
            _ = dispatchJSON(json)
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
    }
}
