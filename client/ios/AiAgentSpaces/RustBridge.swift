import Foundation
import Combine
#if canImport(UIKit)
import UIKit
#endif

#if canImport(ClientAppIosFFI)
import ClientAppIosFFI
#endif

/// Thin C-FFI wrapper around `libclient_app_ios.a` (`aiagent_ios_*`) and `IosTransportAdapter`.
///
/// Architecture & security invariants:
/// - Executes all FFI calls on a dedicated serial background queue so the main thread is never blocked.
/// - Connects Rust's `AppleUrlSessionTransportQueue` to `IosTransportAdapter` (`URLSession`)
///   without holding any business state in Swift.
/// - Enforces strict `bridgeSessionEpoch` + `sessionInstanceId` + `transportInstanceId` fencing on
///   every MainActor callback so rapid origin switches, session recreation, stale poll results,
///   stale auth completions, and delayed transport callbacks can NEVER contaminate the active session.
/// - Invalidates and cancels `URLSession` (`invalidateAndCancel()`) on `logout`, `origin switch`,
///   and `deinit`, and purges origin Keychain credentials on logout or server 401/403 revocation.
/// - Streams attachments up to 25 MiB in 64 KiB staging buffers and 1 MiB file slices (zero >4 MiB
///   Base64 JSON FFI blowup) with immutable `AttachmentOperationSnapshot` fencing across all async
///   boundaries and deterministic temp file cleanup via `AttachmentStagingStore`.
/// - Exposes incremental `MobileDomPatch` polling (`pollDomPatchJSON`) so WKWebView applies
///   minimal region diffs without reloading or destroying `#v8-composer` / `#v8-input` IME state.
@MainActor
final class RustSessionBridge: ObservableObject {
    static let maxAttachmentBytes: UInt64 = AttachmentStagingStore.maxAttachmentBytes
    static let attachmentChunkBytes: Int = 1024 * 1024

    @Published private(set) var currentOrigin: String
    @Published private(set) var isAuthenticated: Bool = false
    @Published private(set) var reauthRequired: Bool = false
    @Published private(set) var isVerifyingSession: Bool = false
    @Published private(set) var shellRevision: UInt64 = 0
    @Published private(set) var originSwitchRevision: UInt64 = 0
    @Published private(set) var lastError: String?

    /// Hook wired by `AiAgentSpacesApp` to purge origin-scoped Keychain credentials on 401/403.
    var onUnauthorizedPurgeKeychain: ((String) -> Void)?

    private let workerQueue = DispatchQueue(
        label: "com.aiagent.spaces.rust-worker",
        qos: .userInitiated
    )
    private let stagingStore = AttachmentStagingStore()
    private var pollTimer: Timer?
    private var transportAdapter: IosTransportAdapter?
    private var pendingAuthCompletion: ((Bool) -> Void)?
    private var terminationObserver: NSObjectProtocol?

    /// Monotonic local epoch rotated on every origin switch or session recreation to fence
    /// all async `workerQueue` and `IosTransportAdapter` callbacks before touching MainActor state.
    private var bridgeSessionEpoch: UInt64 = 1
    private var activeSessionInstanceId: UInt64?
    private var activeTransportInstanceId: UInt64?

    #if canImport(ClientAppIosFFI)
    private var sessionHandle: OpaquePointer?
    #endif

    init(baseURL: String) {
        self.currentOrigin = KeychainSecretStore.normalizeStrictHTTPSOrigin(baseURL) ?? baseURL
        // Sweep any orphaned temporary attachment files left behind after a prior crash.
        let _ = stagingStore.sweepOrphansOnLaunch()
        self.transportAdapter = Self.makeTransportAdapter(
            owner: self,
            bridgeEpoch: self.bridgeSessionEpoch,
            stagingDirectoryPath: self.stagingStore.stagingDirectoryPath
        )

        #if canImport(UIKit)
        self.terminationObserver = NotificationCenter.default.addObserver(
            forName: UIApplication.willTerminateNotification,
            object: nil,
            queue: .main
        ) { [weak self] _ in
            MainActor.assumeIsolated {
                self?.stagingStore.cleanupAllActive(reason: "app_termination")
            }
        }
        #endif

        #if canImport(ClientAppIosFFI)
        self.sessionHandle = self.currentOrigin.withCString { cURL in
            aiagent_ios_create_session(cURL)
        }
        if let handle = self.sessionHandle {
            self.syncActiveIdentityFromHandle(handle)
        } else {
            self.lastError = "Rejected non-HTTPS or invalid backend base URL"
        }
        #else
        self.lastError = "ClientAppIosFFI XCFramework not linked in this build configuration"
        #endif
    }

    deinit {
        if let observer = terminationObserver {
            NotificationCenter.default.removeObserver(observer)
        }
        pollTimer?.invalidate()
        stagingStore.cleanupAllActive(reason: "bridge_deinit")
        transportAdapter?.invalidate(reason: "bridge_deinit")
        transportAdapter = nil
        #if canImport(ClientAppIosFFI)
        if let handle = sessionHandle {
            aiagent_ios_destroy_session(handle)
            sessionHandle = nil
        }
        #endif
    }

    private static func makeTransportAdapter(
        owner: RustSessionBridge,
        bridgeEpoch: UInt64,
        stagingDirectoryPath: String
    ) -> IosTransportAdapter {
        IosTransportAdapter(
            stagingDirectoryPath: stagingDirectoryPath,
            onSubmitResponse: { [weak owner] responseJSON in
                owner?.submitTransportResponseJSON(responseJSON, bridgeEpoch: bridgeEpoch)
            },
            onSubmitSseEvent: { [weak owner] sseEventJSON in
                owner?.submitSseEventJSON(sseEventJSON, bridgeEpoch: bridgeEpoch)
            }
        )
    }

    private func failPendingAuthCompletion() {
        let cb = self.pendingAuthCompletion
        self.pendingAuthCompletion = nil
        cb?(false)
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

    /// Switches to a new validated HTTPS backend origin, destroying the old Rust session,
    /// invalidating and replacing the `URLSession` adapter, purging staged attachment files,
    /// and resetting the WebView skeleton. Safe under rapid consecutive origin switches.
    func switchBackendOrigin(to newOrigin: String, completion: ((Bool) -> Void)? = nil) {
        guard let normalized = KeychainSecretStore.normalizeStrictHTTPSOrigin(newOrigin) else {
            self.lastError = "Invalid HTTPS origin"
            completion?(false)
            return
        }

        self.bridgeSessionEpoch &+= 1
        let targetEpoch = self.bridgeSessionEpoch
        self.activeSessionInstanceId = nil
        self.activeTransportInstanceId = nil

        stagingStore.cleanupAllActive(reason: "origin_switch")
        transportAdapter?.invalidate(reason: "origin_switch")
        transportAdapter = Self.makeTransportAdapter(
            owner: self,
            bridgeEpoch: targetEpoch,
            stagingDirectoryPath: stagingStore.stagingDirectoryPath
        )

        self.isAuthenticated = false
        self.reauthRequired = false
        self.isVerifyingSession = false
        self.lastError = nil
        self.failPendingAuthCompletion()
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
                guard let self, self.bridgeSessionEpoch == targetEpoch else {
                    if let newHandle {
                        aiagent_ios_destroy_session(newHandle)
                    }
                    completion?(false)
                    return
                }
                self.sessionHandle = newHandle
                if let newHandle {
                    self.syncActiveIdentityFromHandle(newHandle)
                } else {
                    self.lastError = "Rejected non-HTTPS or invalid backend base URL"
                }
                self.originSwitchRevision &+= 1
                self.shellRevision &+= 1
                completion?(newHandle != nil)
            }
        }
        #else
        self.originSwitchRevision &+= 1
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
        self.failPendingAuthCompletion()
        self.isVerifyingSession = true
        self.lastError = nil
        self.pendingAuthCompletion = completion
        let expectedEpoch = self.bridgeSessionEpoch

        let obj: [String: Any] = [
            "type": "login_with_token",
            "token": trimmed,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: data, encoding: .utf8) else {
            self.isVerifyingSession = false
            self.lastError = "Failed to encode login action"
            self.failPendingAuthCompletion()
            return
        }
        dispatchJSONAsync(json) { [weak self] resp in
            guard let self, self.bridgeSessionEpoch == expectedEpoch else { return }
            if resp == nil {
                self.isVerifyingSession = false
                if self.lastError == nil {
                    self.lastError = "Session bridge is not ready; please retry"
                }
                self.failPendingAuthCompletion()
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
        let expectedEpoch = self.bridgeSessionEpoch
        workerQueue.async { [weak self] in
            let response: String? = actionJSON.withCString { cJSON in
                guard let rawPtr = aiagent_ios_dispatch_json(handle, cJSON) else {
                    return nil
                }
                defer { aiagent_ios_free_string(rawPtr) }
                return String(cString: rawPtr)
            }
            self?.drainTransportRequestsOnWorkerQueue(handle: handle, expectedEpoch: expectedEpoch)
            Task { @MainActor [weak self] in
                guard let self, self.bridgeSessionEpoch == expectedEpoch, self.sessionHandle == handle else {
                    completion?(nil)
                    return
                }
                if let resp = response {
                    self.updatePublishedFlags(fromJSON: resp, expectedEpoch: expectedEpoch)
                    self.shellRevision &+= 1
                }
                completion?(response)
            }
        }
        #else
        completion?(nil)
        #endif
    }

    /// Requests real backend cancellation of a task (`POST /v1/tasks/{task_id}/cancel`).
    func cancelTask(taskId: String, emergency: Bool = false, completion: ((String?) -> Void)? = nil) {
        let obj: [String: Any] = [
            "type": emergency ? "emergency_stop_task" : "cancel_task",
            "task_id": taskId,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: data, encoding: .utf8) else {
            completion?(nil)
            return
        }
        dispatchJSONAsync(json, completion: completion)
    }

    /// Reconciles task status against real backend `GET /v1/tasks/{task_id}` (e.g. after OutcomeUnknown).
    func reconcileTaskStatus(taskId: String, completion: ((String?) -> Void)? = nil) {
        let obj: [String: Any] = [
            "type": "reconcile_task_status",
            "task_id": taskId,
        ]
        guard let data = try? JSONSerialization.data(withJSONObject: obj),
              let json = String(data: data, encoding: .utf8) else {
            completion?(nil)
            return
        }
        dispatchJSONAsync(json, completion: completion)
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
        self.failPendingAuthCompletion()
        self.isVerifyingSession = true
        self.lastError = nil
        self.pendingAuthCompletion = completion
        let expectedEpoch = self.bridgeSessionEpoch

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
            self?.drainTransportRequestsOnWorkerQueue(handle: handle, expectedEpoch: expectedEpoch)
            Task { @MainActor [weak self] in
                guard let self, self.bridgeSessionEpoch == expectedEpoch, self.sessionHandle == handle else {
                    return
                }
                if let resp = dispatchResp {
                    self.updatePublishedFlags(fromJSON: resp, expectedEpoch: expectedEpoch)
                    if let data = resp.data(using: .utf8),
                       let obj = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
                       (obj["ok"] as? Bool) == false,
                       self.isVerifyingSession {
                        self.isVerifyingSession = false
                        if self.lastError == nil {
                            self.lastError = (obj["error"] as? String) ?? "Session verification failed"
                        }
                        self.failPendingAuthCompletion()
                    }
                } else {
                    self.isVerifyingSession = false
                    if self.lastError == nil {
                        self.lastError = "Session verification bridge unavailable"
                    }
                    self.failPendingAuthCompletion()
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

    /// Logs out: purges staged attachment files, sends `DELETE /v1/auth/session`, invalidates and
    /// replaces `URLSession`, purges origin Keychain credentials, and purges Rust session scope.
    func logoutAndPurge(keychainStore: KeychainSecretStore, reason: String = "user_logout") {
        let originToPurge = self.currentOrigin
        try? keychainStore.purgeOrigin(originToPurge)
        stagingStore.cleanupAllActive(reason: "logout")
        self.isAuthenticated = false
        self.reauthRequired = true
        self.isVerifyingSession = false
        self.lastError = nil
        self.failPendingAuthCompletion()
        self.bridgeSessionEpoch &+= 1
        let logoutEpoch = self.bridgeSessionEpoch

        let obj: [String: Any] = [
            "type": "logout_and_purge",
            "reason": reason,
        ]
        if let data = try? JSONSerialization.data(withJSONObject: obj),
           let json = String(data: data, encoding: .utf8) {
            dispatchJSONAsync(json) { [weak self] _ in
                guard let self, self.bridgeSessionEpoch == logoutEpoch else { return }
                let oldAdapter = self.transportAdapter
                self.transportAdapter = Self.makeTransportAdapter(
                    owner: self,
                    bridgeEpoch: self.bridgeSessionEpoch,
                    stagingDirectoryPath: self.stagingStore.stagingDirectoryPath
                )
                // Allow the queued DELETE /v1/auth/session request a bounded 350ms window
                // to reach the server while local state and Keychain are already purged fail-closed.
                DispatchQueue.global(qos: .utility).asyncAfter(deadline: .now() + 0.35) {
                    oldAdapter?.invalidate(reason: "logout")
                }
            }
        } else {
            transportAdapter?.invalidate(reason: "logout")
            transportAdapter = Self.makeTransportAdapter(
                owner: self,
                bridgeEpoch: self.bridgeSessionEpoch,
                stagingDirectoryPath: self.stagingStore.stagingDirectoryPath
            )
        }
    }

    /// Polls pending backend events on the background queue and triggers incremental DOM patching.
    func pollEventsAsync() {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return }
        let expectedEpoch = self.bridgeSessionEpoch
        workerQueue.async { [weak self] in
            self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle, expectedEpoch: expectedEpoch)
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

    func renderShellCSS() -> String {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_render_shell_css(handle) else {
            return ""
        }
        defer { aiagent_ios_free_string(rawPtr) }
        return String(cString: rawPtr)
        #else
        return ""
        #endif
    }

    func renderShellJS() -> String {
        #if canImport(ClientAppIosFFI)
        guard let rawPtr = aiagent_ios_render_shell_js() else {
            return ""
        }
        defer { aiagent_ios_free_string(rawPtr) }
        return String(cString: rawPtr)
        #else
        return ""
        #endif
    }

    /// Polls a minimal incremental `MobileDomPatch` JSON payload for `window.aiagentApplyDomPatch(...)`.
    func pollDomPatchJSON() -> String? {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_poll_dom_patch_json(handle) else {
            return nil
        }
        defer { aiagent_ios_free_string(rawPtr) }
        return String(cString: rawPtr)
        #else
        return nil
        #endif
    }

    /// Invoked on `.background`: immediately cancels all `URLSessionTask`s, purges staged temp
    /// attachment files, cancels Rust SSE, disconnects Observe WS, and wipes Observe frame buffer.
    func handleBackgroundTransition() {
        stopEventPolling()
        stagingStore.cleanupAllActive(reason: "app_background")
        transportAdapter?.cancelAll(reason: "app_background")
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle,
              let rawPtr = aiagent_ios_on_background(handle) else { return }
        defer { aiagent_ios_free_string(rawPtr) }
        let report = String(cString: rawPtr)
        updatePublishedFlags(fromJSON: report, expectedEpoch: self.bridgeSessionEpoch)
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
        updatePublishedFlags(fromJSON: report, expectedEpoch: self.bridgeSessionEpoch)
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

    /// Starts a real 3-step chunked multimodal upload (up to 25 MiB) for a file picked via
    /// `UIDocumentPickerViewController` with full `AttachmentOperationSnapshot` fencing across
    /// every async boundary and deterministic temp file cleanup.
    func captureAttachmentSnapshot() -> AttachmentOperationSnapshot? {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle else { return nil }
        return Self.captureAttachmentSnapshotSync(handle: handle)
        #else
        return nil
        #endif
    }

    func startChunkedAttachmentUpload(
        fileURL: URL,
        preCapturedSnapshot: AttachmentOperationSnapshot? = nil,
        cleanupSourceAfterStaging: Bool = false
    ) {
        #if canImport(ClientAppIosFFI)
        guard let handle = sessionHandle, self.isAuthenticated, !self.reauthRequired else {
            self.lastError = "Session must be verified before uploading attachments."
            return
        }
        let expectedEpoch = self.bridgeSessionEpoch
        let filename = fileURL.lastPathComponent
        let resourceValues = try? fileURL.resourceValues(forKeys: [.fileSizeKey, .contentTypeKey])
        let reportedSize = UInt64(max(0, resourceValues?.fileSize ?? 0))
        let mimeType = resourceValues?.contentType?.preferredMIMEType ?? "application/octet-stream"

        if reportedSize > Self.maxAttachmentBytes {
            self.lastError = "Attachment must be between 1 byte and 25 MiB."
            return
        }

        // Capture immutable AttachmentOperationSnapshot synchronously (prefer picker-present time).
        guard let initialSnapshot = preCapturedSnapshot ?? Self.captureAttachmentSnapshotSync(handle: handle) else {
            if cleanupSourceAfterStaging {
                try? FileManager.default.removeItem(at: fileURL)
            }
            self.lastError = "Session scope unavailable for attachment upload."
            return
        }

        let localId = UUID().uuidString
        let chunkSize = Self.attachmentChunkBytes
        let staging = self.stagingStore

        workerQueue.async { [weak self] in
            // Boundary 1: Verify snapshot before starting security-scoped access.
            guard Self.verifySnapshotMatchesLive(handle: handle, expected: initialSnapshot) else {
                return
            }

            let accessGranted = fileURL.startAccessingSecurityScopedResource()
            defer {
                if accessGranted {
                    fileURL.stopAccessingSecurityScopedResource()
                }
                if cleanupSourceAfterStaging {
                    try? FileManager.default.removeItem(at: fileURL)
                }
            }

            // Boundary 2 & 3: Single-pass 64 KiB streaming copy + SHA-256 hashing into isolated
            // staging directory, verifying snapshot at every 64 KiB chunk.
            let staged: StagedAttachmentPayload
            do {
                staged = try staging.stageStreaming(
                    from: fileURL,
                    operationId: initialSnapshot.attachmentOperationId,
                    localId: localId,
                    chunkSize: chunkSize,
                    isStillValid: {
                        Self.verifySnapshotMatchesLive(handle: handle, expected: initialSnapshot)
                    }
                )
            } catch AttachmentStagingStore.StagingError.fencedOutDuringStaging {
                return
            } catch AttachmentStagingStore.StagingError.exceedsMaxSize,
                    AttachmentStagingStore.StagingError.emptyFile {
                Task { @MainActor [weak self] in
                    guard let self, self.bridgeSessionEpoch == expectedEpoch else { return }
                    self.lastError = "Attachment must be between 1 byte and 25 MiB."
                }
                return
            } catch {
                Task { @MainActor [weak self] in
                    guard let self, self.bridgeSessionEpoch == expectedEpoch else { return }
                    self.lastError = "Failed to stage attachment for upload"
                }
                return
            }

            // Boundary 4: Re-verify snapshot before JSON encoding & FFI dispatch.
            guard Self.verifySnapshotMatchesLive(handle: handle, expected: initialSnapshot) else {
                staging.cleanup(operationId: staged.operationId)
                return
            }

            let obj: [String: Any] = [
                "type": "start_chunked_attachment_upload",
                "local_id": localId,
                "filename": filename,
                "mime_type": mimeType,
                "byte_length": staged.totalBytes,
                "sha256": staged.totalSha256,
                "file_path": staged.stagedURL.path,
                "chunk_size": staged.chunkSize,
                "chunk_sha256s": staged.chunkSha256s,
                "operation_snapshot": initialSnapshot.toDictionary(),
            ]
            guard let data = try? JSONSerialization.data(withJSONObject: obj),
                  let json = String(data: data, encoding: .utf8) else {
                staging.cleanup(operationId: staged.operationId)
                Task { @MainActor [weak self] in
                    guard let self, self.bridgeSessionEpoch == expectedEpoch else { return }
                    self.lastError = "Failed to encode attachment upload payload"
                }
                return
            }

            // Boundary 5: Dispatch into Rust directly on workerQueue (still fenced by snapshot).
            let response: String? = json.withCString { cJSON in
                guard let rawPtr = aiagent_ios_dispatch_json(handle, cJSON) else {
                    return nil
                }
                defer { aiagent_ios_free_string(rawPtr) }
                return String(cString: rawPtr)
            }

            let accepted = response
                .flatMap { $0.data(using: .utf8) }
                .flatMap { try? JSONSerialization.jsonObject(with: $0) as? [String: Any] }
                .flatMap { $0["ok"] as? Bool } ?? false

            if !accepted {
                staging.cleanup(operationId: staged.operationId)
            }

            self?.drainTransportRequestsOnWorkerQueue(handle: handle, expectedEpoch: expectedEpoch)
            Task { @MainActor [weak self] in
                guard let self, self.bridgeSessionEpoch == expectedEpoch, self.sessionHandle == handle else {
                    if !accepted {
                        staging.cleanup(operationId: staged.operationId)
                    }
                    return
                }
                if let resp = response {
                    self.updatePublishedFlags(fromJSON: resp, expectedEpoch: expectedEpoch)
                    self.shellRevision &+= 1
                }
            }
        }
        #else
        self.lastError = "ClientAppIosFFI XCFramework not linked"
        #endif
    }

    // MARK: - Transport Queue Bridge (called from IosTransportAdapter background queue)

    private nonisolated func submitTransportResponseJSON(_ responseJSON: String, bridgeEpoch: UInt64) {
        #if canImport(ClientAppIosFFI)
        Task { @MainActor [weak self] in
            guard let self,
                  self.bridgeSessionEpoch == bridgeEpoch,
                  let handle = self.sessionHandle else { return }
            self.workerQueue.async { [weak self] in
                responseJSON.withCString { cResp in
                    if let ptr = aiagent_ios_submit_transport_response_json(handle, cResp) {
                        aiagent_ios_free_string(ptr)
                    }
                }
                self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle, expectedEpoch: bridgeEpoch)
            }
        }
        #endif
    }

    private nonisolated func submitSseEventJSON(_ sseEventJSON: String, bridgeEpoch: UInt64) {
        #if canImport(ClientAppIosFFI)
        Task { @MainActor [weak self] in
            guard let self,
                  self.bridgeSessionEpoch == bridgeEpoch,
                  let handle = self.sessionHandle else { return }
            self.workerQueue.async { [weak self] in
                sseEventJSON.withCString { cEvt in
                    if let ptr = aiagent_ios_submit_sse_event_json(handle, cEvt) {
                        aiagent_ios_free_string(ptr)
                    }
                }
                self?.pollEventsAndDrainTransportOnWorkerQueue(handle: handle, expectedEpoch: bridgeEpoch)
            }
        }
        #endif
    }

    #if canImport(ClientAppIosFFI)
    private func syncActiveIdentityFromHandle(_ handle: OpaquePointer) {
        let getStateJSON = #"{"type":"get_state"}"#
        let resp: String? = getStateJSON.withCString { cJSON in
            guard let ptr = aiagent_ios_dispatch_json(handle, cJSON) else { return nil }
            defer { aiagent_ios_free_string(ptr) }
            return String(cString: ptr)
        }
        if let resp,
           let data = resp.data(using: .utf8),
           let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
           let state = dict["state"] as? [String: Any] {
            if let sid = state["session_instance_id"] as? NSNumber {
                self.activeSessionInstanceId = sid.uint64Value
            }
            if let tid = state["transport_instance_id"] as? NSNumber {
                self.activeTransportInstanceId = tid.uint64Value
            }
        }
    }

    private nonisolated static func captureAttachmentSnapshotSync(
        handle: OpaquePointer
    ) -> AttachmentOperationSnapshot? {
        guard let ptr = aiagent_ios_capture_attachment_snapshot_json(handle) else { return nil }
        defer { aiagent_ios_free_string(ptr) }
        let json = String(cString: ptr)
        guard let data = json.data(using: .utf8) else { return nil }
        struct CaptureEnvelope: Decodable {
            let ok: Bool
            let snapshot: AttachmentOperationSnapshot?
        }
        guard let env = try? JSONDecoder().decode(CaptureEnvelope.self, from: data),
              env.ok,
              let snap = env.snapshot else {
            return nil
        }
        return snap
    }

    private nonisolated static func verifySnapshotMatchesLive(
        handle: OpaquePointer,
        expected: AttachmentOperationSnapshot
    ) -> Bool {
        guard let live = captureAttachmentSnapshotSync(handle: handle) else {
            return false
        }
        return expected.matchesScope(of: live)
    }

    private nonisolated func drainTransportRequestsOnWorkerQueue(
        handle: OpaquePointer,
        expectedEpoch: UInt64
    ) {
        guard let ptr = aiagent_ios_poll_transport_requests_json(handle) else { return }
        defer { aiagent_ios_free_string(ptr) }
        let json = String(cString: ptr)
        Task { @MainActor [weak self] in
            guard let self,
                  self.bridgeSessionEpoch == expectedEpoch,
                  self.sessionHandle == handle else { return }
            self.transportAdapter?.handlePolledRequestsJSON(json)
        }
    }

    private nonisolated func processAndAckPendingSecurityEffectsOnWorkerQueue(
        handle: OpaquePointer,
        pollJSON: String
    ) {
        guard let data = pollJSON.data(using: .utf8),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let effects = dict["pending_security_effects"] as? [String: Any] else {
            return
        }
        let sessionInstanceId = effects["session_instance_id"] as? String
        let generation = (effects["generation"] as? NSNumber)?.uint64Value
        let purgeSecret = (effects["purge_secret_store"] as? Bool) ?? false
        let purgeAllKv = (effects["purge_all_kv"] as? Bool) ?? false
        let prefixes = (effects["purge_kv_prefixes"] as? [String]) ?? []
        let urls = (effects["revoke_object_urls"] as? [String]) ?? []
        let urlsOverflowed = (effects["revoked_object_urls_overflowed"] as? Bool) ?? false
        if !purgeSecret && !purgeAllKv && prefixes.isEmpty && urls.isEmpty && !urlsOverflowed {
            return
        }

        var ackDict: [String: Any] = [:]
        var metaCount = 0
        if let sessionInstanceId, !sessionInstanceId.isEmpty {
            ackDict["session_instance_id"] = sessionInstanceId
            metaCount += 1
        }
        if let generation {
            ackDict["generation"] = generation
            metaCount += 1
        }
        if purgeSecret {
            do {
                try KeychainSecretStore().purgeAll()
                ackDict["purged_secret_store"] = true
            } catch {
                // Fail-closed: omit purged_secret_store so Rust retains the pending purge for retry.
            }
        }
        if purgeAllKv {
            if let bundleId = Bundle.main.bundleIdentifier, !bundleId.isEmpty {
                UserDefaults.standard.removePersistentDomain(forName: bundleId)
            } else {
                let defaults = UserDefaults.standard
                for key in defaults.dictionaryRepresentation().keys {
                    defaults.removeObject(forKey: key)
                }
            }
            ackDict["purged_all_kv"] = true
        } else if !prefixes.isEmpty {
            let defaults = UserDefaults.standard
            let allKeys = Array(defaults.dictionaryRepresentation().keys)
            for prefix in prefixes {
                for key in allKeys where key.hasPrefix(prefix) {
                    defaults.removeObject(forKey: key)
                }
            }
            ackDict["purged_kv_prefixes"] = prefixes
        }
        if urlsOverflowed || !urls.isEmpty {
            // Notify WKWebView host synchronously on MainActor BEFORE acknowledging to Rust.
            let postRevoke = {
                NotificationCenter.default.post(
                    name: Notification.Name("AiAgentRevokeObjectUrls"),
                    object: nil,
                    userInfo: [
                        "urls": urls,
                        "overflowed": urlsOverflowed,
                    ]
                )
            }
            if Thread.isMainThread {
                postRevoke()
            } else {
                DispatchQueue.main.sync(execute: postRevoke)
            }
            if urlsOverflowed {
                ackDict["acknowledged_url_overflow"] = true
            } else {
                ackDict["revoked_object_urls"] = urls
            }
        }
        guard ackDict.count > metaCount,
              let ackData = try? JSONSerialization.data(withJSONObject: ackDict),
              let ackJSON = String(data: ackData, encoding: .utf8) else {
            return
        }
        ackJSON.withCString { cStr in
            if let ackPtr = aiagent_ios_ack_security_effects_json(handle, cStr) {
                defer { aiagent_ios_free_string(ackPtr) }
                let ackResp = String(cString: ackPtr)
                if let respData = ackResp.data(using: .utf8),
                   let respObj = try? JSONSerialization.jsonObject(with: respData) as? [String: Any],
                   (respObj["ok"] as? Bool) == false {
                    // Leave remaining effects pending for next poll cycle if Rust rejected a stale ACK.
                }
            }
        }
    }

    private nonisolated func pollEventsAndDrainTransportOnWorkerQueue(
        handle: OpaquePointer,
        expectedEpoch: UInt64
    ) {
        guard let ptr = aiagent_ios_poll_events_json(handle) else { return }
        defer { aiagent_ios_free_string(ptr) }
        let json = String(cString: ptr)
        processAndAckPendingSecurityEffectsOnWorkerQueue(handle: handle, pollJSON: json)
        drainTransportRequestsOnWorkerQueue(handle: handle, expectedEpoch: expectedEpoch)

        Task { @MainActor [weak self] in
            guard let self,
                  self.bridgeSessionEpoch == expectedEpoch,
                  self.sessionHandle == handle else { return }
            self.updatePublishedFlags(fromJSON: json, expectedEpoch: expectedEpoch)
            if let data = json.data(using: .utf8),
               let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let count = dict["event_count"] as? Int,
               count > 0 {
                self.shellRevision &+= 1
            }
        }
    }
    #endif

    private func updatePublishedFlags(fromJSON json: String, expectedEpoch: UInt64) {
        guard self.bridgeSessionEpoch == expectedEpoch else { return }
        guard let data = json.data(using: .utf8),
              let dict = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            return
        }

        // Verify sessionInstanceId / transportInstanceId before mutating any published state.
        var verifiedOrigin = self.currentOrigin
        if let state = dict["state"] as? [String: Any] {
            if let sidNum = state["session_instance_id"] as? NSNumber {
                let incomingSid = sidNum.uint64Value
                if let activeSid = self.activeSessionInstanceId, activeSid != incomingSid {
                    return
                }
                self.activeSessionInstanceId = incomingSid
            }
            if let tidNum = state["transport_instance_id"] as? NSNumber {
                let incomingTid = tidNum.uint64Value
                if let activeTid = self.activeTransportInstanceId, activeTid != incomingTid {
                    return
                }
                self.activeTransportInstanceId = incomingTid
            }
            if let baseURL = state["base_url"] as? String, !baseURL.isEmpty {
                verifiedOrigin = baseURL
            }
        }

        if let reauth = dict["reauth_required"] as? Bool {
            self.reauthRequired = reauth
            if reauth {
                self.isAuthenticated = false
            }
        }
        if let state = dict["state"] as? [String: Any] {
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
                    self.dispatchJSONAsync(#"{"type":"load_workspace"}"#)
                } else if kind == "session_verification_failed" {
                    self.isVerifyingSession = false
                    self.isAuthenticated = false
                    self.reauthRequired = true
                    self.stagingStore.cleanupAllActive(reason: "auth_revocation")
                    let detail = (ev["detail"] as? String) ?? ""
                    if detail.contains("401") || detail.contains("403") {
                        self.onUnauthorizedPurgeKeychain?(verifiedOrigin)
                    }
                    if !detail.isEmpty {
                        self.lastError = "Authentication failed (\(detail))"
                    } else {
                        self.lastError = "Authentication failed"
                    }
                    self.failPendingAuthCompletion()
                } else if kind == "logged_out" {
                    self.isVerifyingSession = false
                    self.isAuthenticated = false
                    self.reauthRequired = true
                    self.stagingStore.cleanupAllActive(reason: "logged_out")
                    self.onUnauthorizedPurgeKeychain?(verifiedOrigin)
                }
            }
        }

        if let err = dict["error"] as? String, !err.isEmpty {
            self.lastError = err
        }
    }
}
