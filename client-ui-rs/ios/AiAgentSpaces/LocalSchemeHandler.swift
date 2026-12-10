import Foundation
import WebKit

/// Serves locally generated, zero-React Rust-authored DOM, CSS, and JS over the custom
/// `aiagent-app://` scheme (enforcing hardened CSP with zero `'unsafe-inline'`) and blocks
/// all arbitrary external WebView navigations via `WKNavigationDelegate`.
final class LocalSchemeHandler: NSObject, WKURLSchemeHandler, WKNavigationDelegate {
    static let scheme = "aiagent-app"
    static let shellEntryURL = URL(string: "aiagent-app://shell/index.html")!
    static let shellCssURL = URL(string: "aiagent-app://shell/app.css")!
    static let shellJsURL = URL(string: "aiagent-app://shell/app.js")!

    private let renderHTML: @MainActor () -> String
    private let renderCSS: @MainActor () -> String
    private let renderJS: @MainActor () -> String

    init(
        renderHTML: @escaping @MainActor () -> String,
        renderCSS: @escaping @MainActor () -> String = { "" },
        renderJS: @escaping @MainActor () -> String = { "" }
    ) {
        self.renderHTML = renderHTML
        self.renderCSS = renderCSS
        self.renderJS = renderJS
        super.init()
    }

    // MARK: - WKURLSchemeHandler

    func webView(_ webView: WKWebView, start urlSchemeTask: WKURLSchemeTask) {
        guard let url = urlSchemeTask.request.url,
              url.scheme?.lowercased() == Self.scheme else {
            let error = NSError(
                domain: "com.aiagent.spaces.ios.scheme",
                code: NSURLErrorUnsupportedURL,
                userInfo: [NSLocalizedDescriptionKey: "Only aiagent-app:// local shell URLs are permitted"]
            )
            urlSchemeTask.didFailWithError(error)
            return
        }

        Task { @MainActor in
            let (body, mimeType): (String, String)
            switch url.path {
            case "/app.css":
                (body, mimeType) = (self.renderCSS(), "text/css")
            case "/app.js":
                (body, mimeType) = (self.renderJS(), "application/javascript")
            default:
                (body, mimeType) = (self.renderHTML(), "text/html")
            }
            let data = Data(body.utf8)
            let headers: [String: String] = [
                "Content-Type": "\(mimeType); charset=utf-8",
                "Content-Length": "\(data.count)",
                "Content-Security-Policy": "default-src 'none'; style-src aiagent-app:; script-src aiagent-app:; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none';",
            ]
            let response = HTTPURLResponse(
                url: url,
                statusCode: 200,
                httpVersion: "HTTP/1.1",
                headerFields: headers
            ) ?? URLResponse(
                url: url,
                mimeType: mimeType,
                expectedContentLength: data.count,
                textEncodingName: "utf-8"
            )
            urlSchemeTask.didReceive(response)
            urlSchemeTask.didReceive(data)
            urlSchemeTask.didFinish()
        }
    }

    func webView(_ webView: WKWebView, stop urlSchemeTask: WKURLSchemeTask) {
        // Synchronous in-memory response; no background network task to cancel.
    }

    // MARK: - WKNavigationDelegate

    func webView(
        _ webView: WKWebView,
        decidePolicyFor navigationAction: WKNavigationAction,
        decisionHandler: @escaping (WKNavigationActionPolicy) -> Void
    ) {
        guard let url = navigationAction.request.url,
              url.scheme?.lowercased() == Self.scheme else {
            // Strictly block external http://, https://, file://, javascript:, data: navigations.
            decisionHandler(.cancel)
            return
        }
        decisionHandler(.allow)
    }
}
