import Foundation

/// Thin OS/ATS/TLS `URLSession` transport adapter for `client-app-ios`.
///
/// Architecture invariants (see `adr-ios-transport.md`):
/// - Holds ZERO business state (all auth, workspace, chat, approval, SSE, retry, and Observe logic
///   lives exclusively in Rust `client-app-ios`).
/// - Uses `URLSessionConfiguration.ephemeral` (no disk cache, no persistent cookie storage).
/// - Enforces strict Apple ATS & system TLS trust evaluation (NEVER bypasses TLS validation).
/// - Forbids plaintext `http://` requests and rejects cross-origin or HTTPS->HTTP redirects
///   fail-closed so `Authorization`, `Cookie`, and `X-CSRF-Token` are never leaked across origins.
/// - Cancels all in-flight `URLSessionTask` instances immediately on `.background`, `logout`,
///   origin switch, or `deinit`.
final class IosTransportAdapter: NSObject, URLSessionDataDelegate, URLSessionTaskDelegate {
    struct QueuedRequest: Decodable {
        let request_id: String
        let generation: UInt64
        let session_epoch: UInt64
        let method: String
        let url: String
        let headers: [String: String]
        let body: String?
        let body_base64: String?
        let is_sse: Bool
        let retry_after_ms: UInt64?
    }

    struct PollRequestsEnvelope: Decodable {
        let ok: Bool
        let generation: UInt64
        let session_epoch: UInt64
        let cancelled_before_generation: UInt64
        let requests: [QueuedRequest]
        let error: String?
    }

    private struct ActiveTaskState {
        let requestId: String
        let generation: UInt64
        let sessionEpoch: UInt64
        let isSSE: Bool
        let originalOrigin: String
        var statusCode: Int = 0
        var responseHeaders: [String: String] = [:]
        var bodyBuffer: Data = Data()
        var sseConnectedSent: Bool = false
    }

    typealias ResponseSubmitHandler = (_ responseJSON: String) -> Void
    typealias SseSubmitHandler = (_ sseEventJSON: String) -> Void

    private let stateQueue = DispatchQueue(
        label: "com.aiagent.spaces.ios-transport-adapter",
        qos: .userInitiated
    )
    private let delegateOperationQueue: OperationQueue
    private var urlSession: URLSession!

    private var activeTasks: [Int: ActiveTaskState] = [:]
    private var taskByIdentifier: [Int: URLSessionDataTask] = [:]
    private var minActiveGeneration: UInt64 = 0

    private let onSubmitResponse: ResponseSubmitHandler
    private let onSubmitSseEvent: SseSubmitHandler

    init(
        onSubmitResponse: @escaping ResponseSubmitHandler,
        onSubmitSseEvent: @escaping SseSubmitHandler
    ) {
        self.onSubmitResponse = onSubmitResponse
        self.onSubmitSseEvent = onSubmitSseEvent
        self.delegateOperationQueue = OperationQueue()
        self.delegateOperationQueue.name = "com.aiagent.spaces.urlsession-delegate"
        self.delegateOperationQueue.maxConcurrentOperationCount = 1
        super.init()

        let config = URLSessionConfiguration.ephemeral
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        config.urlCache = nil
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        config.waitsForConnectivity = false
        config.timeoutIntervalForRequest = 30
        config.timeoutIntervalForResource = 300
        self.urlSession = URLSession(
            configuration: config,
            delegate: self,
            delegateQueue: delegateOperationQueue
        )
    }

    deinit {
        cancelAll(reason: "adapter_deinit")
        urlSession?.invalidateAndCancel()
    }

    /// Processes a JSON payload returned by `aiagent_ios_poll_transport_requests_json`.
    func handlePolledRequestsJSON(_ json: String) {
        guard let data = json.data(using: .utf8),
              let envelope = try? JSONDecoder().decode(PollRequestsEnvelope.self, from: data),
              envelope.ok else {
            return
        }

        if envelope.cancelled_before_generation > 0 {
            cancelBefore(generation: envelope.cancelled_before_generation)
        }

        for req in envelope.requests {
            scheduleRequest(req)
        }
    }

    /// Cancels all active HTTP & SSE tasks whose `generation < minGeneration`.
    func cancelBefore(generation minGeneration: UInt64) {
        stateQueue.async { [weak self] in
            guard let self else { return }
            if minGeneration > self.minActiveGeneration {
                self.minActiveGeneration = minGeneration
            }
            let staleIds = self.activeTasks
                .filter { $0.value.generation < self.minActiveGeneration }
                .map { $0.key }
            for taskId in staleIds {
                self.taskByIdentifier[taskId]?.cancel()
                self.taskByIdentifier.removeValue(forKey: taskId)
                self.activeTasks.removeValue(forKey: taskId)
            }
        }
    }

    /// Immediately cancels every active `URLSessionDataTask` (called on `.background`, `logout`, `deinit`).
    func cancelAll(reason: String) {
        let _ = reason
        stateQueue.async { [weak self] in
            guard let self else { return }
            self.minActiveGeneration &+= 1
            for (_, task) in self.taskByIdentifier {
                task.cancel()
            }
            self.taskByIdentifier.removeAll()
            self.activeTasks.removeAll()
        }
    }

    private func scheduleRequest(_ req: QueuedRequest) {
        let delayMs = req.retry_after_ms ?? 0
        if delayMs > 0 {
            let deadline = DispatchTime.now() + .milliseconds(Int(min(delayMs, 30_000)))
            stateQueue.asyncAfter(deadline: deadline) { [weak self] in
                self?.startRequestOnStateQueue(req)
            }
        } else {
            stateQueue.async { [weak self] in
                self?.startRequestOnStateQueue(req)
            }
        }
    }

    private func startRequestOnStateQueue(_ req: QueuedRequest) {
        if req.generation < minActiveGeneration {
            return
        }

        guard let url = URL(string: req.url),
              let scheme = url.scheme?.lowercased(),
              scheme == "https",
              let origin = Self.canonicalOrigin(for: url) else {
            submitLocalError(
                for: req,
                message: "rejected_non_https_or_invalid_url"
            )
            return
        }

        var urlRequest = URLRequest(url: url)
        urlRequest.httpMethod = req.method
        urlRequest.cachePolicy = .reloadIgnoringLocalCacheData
        urlRequest.httpShouldHandleCookies = false
        for (headerKey, headerVal) in req.headers {
            urlRequest.setValue(headerVal, forHTTPHeaderField: headerKey)
        }

        if let b64 = req.body_base64, let rawData = Data(base64Encoded: b64) {
            urlRequest.httpBody = rawData
        } else if let bodyText = req.body {
            urlRequest.httpBody = bodyText.data(using: .utf8)
        }

        let task = urlSession.dataTask(with: urlRequest)
        let taskId = task.taskIdentifier
        activeTasks[taskId] = ActiveTaskState(
            requestId: req.request_id,
            generation: req.generation,
            sessionEpoch: req.session_epoch,
            isSSE: req.is_sse,
            originalOrigin: origin
        )
        taskByIdentifier[taskId] = task
        task.resume()
    }

    // MARK: - URLSessionTaskDelegate (Cross-Origin Redirect Protection)

    func urlSession(
        _ session: URLSession,
        task: URLSessionTask,
        willPerformHTTPRedirection response: HTTPURLResponse,
        newRequest request: URLRequest,
        completionHandler: @escaping (URLRequest?) -> Void
    ) {
        stateQueue.async { [weak self] in
            guard let self,
                  let state = self.activeTasks[task.taskIdentifier],
                  let targetURL = request.url,
                  let targetScheme = targetURL.scheme?.lowercased(),
                  targetScheme == "https",
                  let targetOrigin = Self.canonicalOrigin(for: targetURL),
                  targetOrigin == state.originalOrigin else {
                // Fail-closed: never follow non-HTTPS or cross-origin redirects with credentials.
                completionHandler(nil)
                return
            }
            completionHandler(request)
        }
    }

    // MARK: - URLSessionDataDelegate

    func urlSession(
        _ session: URLSession,
        dataTask: URLSessionDataTask,
        didReceive response: URLResponse,
        completionHandler: @escaping (URLSession.ResponseDisposition) -> Void
    ) {
        let taskId = dataTask.taskIdentifier
        let httpResp = response as? HTTPURLResponse
        let statusCode = httpResp?.statusCode ?? 0
        let headers = Self.extractHeaders(httpResp)

        stateQueue.async { [weak self] in
            guard let self, var state = self.activeTasks[taskId] else {
                completionHandler(.cancel)
                return
            }
            if state.generation < self.minActiveGeneration {
                self.activeTasks.removeValue(forKey: taskId)
                self.taskByIdentifier.removeValue(forKey: taskId)
                completionHandler(.cancel)
                return
            }

            state.statusCode = statusCode
            state.responseHeaders = headers

            if state.isSSE {
                if statusCode == 200 {
                    state.sseConnectedSent = true
                    self.activeTasks[taskId] = state
                    self.emitSseJSON(
                        requestId: state.requestId,
                        generation: state.generation,
                        sessionEpoch: state.sessionEpoch,
                        status: 200,
                        connected: true,
                        disconnected: false,
                        chunk: nil,
                        error: nil
                    )
                    completionHandler(.allow)
                } else {
                    self.activeTasks.removeValue(forKey: taskId)
                    self.taskByIdentifier.removeValue(forKey: taskId)
                    self.emitSseJSON(
                        requestId: state.requestId,
                        generation: state.generation,
                        sessionEpoch: state.sessionEpoch,
                        status: statusCode,
                        connected: false,
                        disconnected: true,
                        chunk: nil,
                        error: "http_status_\(statusCode)"
                    )
                    completionHandler(.cancel)
                }
            } else {
                self.activeTasks[taskId] = state
                completionHandler(.allow)
            }
        }
    }

    func urlSession(_ session: URLSession, dataTask: URLSessionDataTask, didReceive data: Data) {
        let taskId = dataTask.taskIdentifier
        stateQueue.async { [weak self] in
            guard let self, var state = self.activeTasks[taskId] else { return }
            if state.generation < self.minActiveGeneration {
                dataTask.cancel()
                self.activeTasks.removeValue(forKey: taskId)
                self.taskByIdentifier.removeValue(forKey: taskId)
                return
            }
            if state.isSSE {
                if let chunkText = String(data: data, encoding: .utf8), !chunkText.isEmpty {
                    self.emitSseJSON(
                        requestId: state.requestId,
                        generation: state.generation,
                        sessionEpoch: state.sessionEpoch,
                        status: nil,
                        connected: false,
                        disconnected: false,
                        chunk: chunkText,
                        error: nil
                    )
                }
            } else {
                // Enforce 4 MiB body cap fail-closed to match Rust FFI boundary limit.
                if state.bodyBuffer.count + data.count > 4 * 1024 * 1024 {
                    self.activeTasks.removeValue(forKey: taskId)
                    self.taskByIdentifier.removeValue(forKey: taskId)
                    dataTask.cancel()
                    self.emitResponseJSON(
                        requestId: state.requestId,
                        generation: state.generation,
                        sessionEpoch: state.sessionEpoch,
                        status: 0,
                        headers: [:],
                        bodyText: nil,
                        bodyBase64: nil,
                        error: "http_response_exceeds_4mib_cap"
                    )
                    return
                }
                state.bodyBuffer.append(data)
                self.activeTasks[taskId] = state
            }
        }
    }

    func urlSession(_ session: URLSession, task: URLSessionTask, didCompleteWithError error: Error?) {
        let taskId = task.taskIdentifier
        stateQueue.async { [weak self] in
            guard let self, let state = self.activeTasks.removeValue(forKey: taskId) else {
                self?.taskByIdentifier.removeValue(forKey: taskId)
                return
            }
            self.taskByIdentifier.removeValue(forKey: taskId)

            if state.generation < self.minActiveGeneration {
                return
            }

            if let urlErr = error as? URLError, urlErr.code == .cancelled {
                if state.isSSE {
                    self.emitSseJSON(
                        requestId: state.requestId,
                        generation: state.generation,
                        sessionEpoch: state.sessionEpoch,
                        status: nil,
                        connected: false,
                        disconnected: true,
                        chunk: nil,
                        error: "cancelled"
                    )
                }
                return
            }

            if state.isSSE {
                let errReason = error.map { Self.redactedErrorDescription($0) } ?? "end_of_stream"
                self.emitSseJSON(
                    requestId: state.requestId,
                    generation: state.generation,
                    sessionEpoch: state.sessionEpoch,
                    status: nil,
                    connected: false,
                    disconnected: true,
                    chunk: nil,
                    error: errReason
                )
            } else {
                let bodyText = String(data: state.bodyBuffer, encoding: .utf8)
                let errText = error.map { Self.redactedErrorDescription($0) }
                self.emitResponseJSON(
                    requestId: state.requestId,
                    generation: state.generation,
                    sessionEpoch: state.sessionEpoch,
                    status: error == nil ? state.statusCode : 0,
                    headers: state.responseHeaders,
                    body: bodyText,
                    error: errText
                )
            }
        }
    }

    // MARK: - Helpers

    private func submitLocalError(for req: QueuedRequest, message: String) {
        if req.is_sse {
            emitSseJSON(
                requestId: req.request_id,
                generation: req.generation,
                sessionEpoch: req.session_epoch,
                status: nil,
                connected: false,
                disconnected: true,
                chunk: nil,
                error: message
            )
        } else {
            emitResponseJSON(
                requestId: req.request_id,
                generation: req.generation,
                sessionEpoch: req.session_epoch,
                status: 0,
                headers: [:],
                body: nil,
                error: message
            )
        }
    }

    private func emitResponseJSON(
        requestId: String,
        generation: UInt64,
        sessionEpoch: UInt64,
        status: Int,
        headers: [String: String],
        body: String?,
        error: String?
    ) {
        var payload: [String: Any] = [
            "request_id": requestId,
            "generation": generation,
            "session_epoch": sessionEpoch,
            "status": status,
            "headers": headers,
        ]
        if let body {
            payload["body"] = body
        }
        if let error {
            payload["error"] = error
        }
        if let data = try? JSONSerialization.data(withJSONObject: payload),
           let json = String(data: data, encoding: .utf8) {
            onSubmitResponse(json)
        }
    }

    private func emitSseJSON(
        requestId: String,
        generation: UInt64,
        sessionEpoch: UInt64,
        status: Int?,
        connected: Bool,
        disconnected: Bool,
        chunk: String?,
        error: String?
    ) {
        var payload: [String: Any] = [
            "request_id": requestId,
            "generation": generation,
            "session_epoch": sessionEpoch,
            "connected": connected,
            "disconnected": disconnected,
        ]
        if let status {
            payload["status"] = status
        }
        if let chunk {
            payload["chunk"] = chunk
        }
        if let error {
            payload["error"] = error
        }
        if let data = try? JSONSerialization.data(withJSONObject: payload),
           let json = String(data: data, encoding: .utf8) {
            onSubmitSseEvent(json)
        }
    }

    private static func extractHeaders(_ response: HTTPURLResponse?) -> [String: String] {
        guard let all = response?.allHeaderFields else { return [:] }
        var mapped: [String: String] = [:]
        for (k, v) in all {
            if let keyStr = k as? String {
                mapped[keyStr.lowercased()] = "\(v)"
            }
        }
        return mapped
    }

    private static func canonicalOrigin(for url: URL) -> String? {
        guard let scheme = url.scheme?.lowercased(),
              let host = url.host?.lowercased(),
              !host.isEmpty else {
            return nil
        }
        let port = url.port ?? (scheme == "https" ? 443 : 80)
        return "\(scheme)://\(host):\(port)"
    }

    /// Produces a safe, credential-free transport error code/description.
    private static func redactedErrorDescription(_ error: Error) -> String {
        let nsErr = error as NSError
        return "\(nsErr.domain)(\(nsErr.code))"
    }
}
