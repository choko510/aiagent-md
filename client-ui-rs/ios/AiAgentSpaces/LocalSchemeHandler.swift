import Foundation
import WebKit

/// Serves locally generated, zero-React Rust-authored DOM over the custom `aiagent-app://` scheme
/// and blocks all arbitrary external WebView navigations via `WKNavigationDelegate`.
final class LocalSchemeHandler: NSObject, WKURLSchemeHandler, WKNavigationDelegate {
    static let scheme = "aiagent-app"
    static let shellEntryURL = URL(string: "aiagent-app://shell/index.html")!

    private let renderHTML: @MainActor () -> String

    init(renderHTML: @escaping @MainActor () -> String) {
        self.renderHTML = renderHTML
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
            let html = self.renderHTML()
            let data = Data(html.utf8)
            let response = URLResponse(
                url: url,
                mimeType: "text/html",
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
