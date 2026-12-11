import Foundation
import Security

/// Fail-closed, origin-scoped iOS Keychain credential store.
///
/// Strictly enforces:
/// - `kSecAttrAccessibleWhenUnlockedThisDeviceOnly` (no backup transfer / no unlocked-out access)
/// - `kSecAttrSynchronizable = kCFBooleanFalse` (forbids iCloud Keychain sync)
/// - Origin-bound Keychain account keys so credentials stored for Origin A are NEVER read or
///   auto-sent to Origin B when switching backend servers
/// - Zero `UserDefaults` or plaintext file fallback
final class KeychainSecretStore {
    static let defaultService = "aiagent.ios.keychain.session"
    static let sessionTokenKey = "aiagent.session.bearer_token"
    static let csrfTokenKey = "aiagent.session.csrf_token"
    static let activeOriginKey = "aiagent.session.active_origin"

    struct OriginCredentials {
        let bearerToken: String?
        let csrfToken: String?

        var hasCredentials: Bool {
            if let token = bearerToken, !token.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
                return true
            }
            return false
        }
    }

    enum KeychainError: Error {
        case invalidEncoding
        case invalidOrigin
        case unhandledStatus(OSStatus)
    }

    private let service: String

    init(service: String = KeychainSecretStore.defaultService) {
        self.service = service
    }

    /// Normalizes a strict HTTPS backend origin (`https://host[:port][path]`) for Keychain scoping.
    /// Returns `nil` for non-HTTPS, userinfo, query, fragment, whitespace, or malformed URLs.
    static func normalizeStrictHTTPSOrigin(_ raw: String) -> String? {
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty, trimmed.count <= 512 else { return nil }
        if trimmed.contains("?") || trimmed.contains("#") || trimmed.contains("@") {
            return nil
        }
        if trimmed.unicodeScalars.contains(where: { CharacterSet.whitespacesAndNewlines.contains($0) || CharacterSet.controlCharacters.contains($0) }) {
            return nil
        }
        guard let components = URLComponents(string: trimmed),
              let scheme = components.scheme?.lowercased(),
              scheme == "https",
              let host = components.host?.lowercased(),
              !host.isEmpty else {
            return nil
        }
        var normalized = "https://\(host)"
        if let port = components.port {
            normalized += ":\(port)"
        }
        let cleanPath = components.path.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
        if !cleanPath.isEmpty {
            normalized += "/\(cleanPath)"
        }
        return normalized
    }

    static func scopedKey(_ baseKey: String, forOrigin origin: String) -> String? {
        guard let normalized = normalizeStrictHTTPSOrigin(origin) else { return nil }
        return "\(baseKey)@\(normalized)"
    }

    func storeSessionCredentials(origin: String, bearerToken: String, csrfToken: String?) throws {
        guard let normalized = Self.normalizeStrictHTTPSOrigin(origin),
              let tokenKey = Self.scopedKey(Self.sessionTokenKey, forOrigin: normalized),
              let csrfKey = Self.scopedKey(Self.csrfTokenKey, forOrigin: normalized) else {
            throw KeychainError.invalidOrigin
        }
        try storeSecret(key: tokenKey, value: bearerToken)
        if let csrf = csrfToken, !csrf.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty {
            try storeSecret(key: csrfKey, value: csrf)
        } else {
            try deleteSecret(key: csrfKey)
        }
        try storeSecret(key: Self.activeOriginKey, value: normalized)
    }

    func readSessionCredentials(origin: String) -> OriginCredentials {
        guard let normalized = Self.normalizeStrictHTTPSOrigin(origin),
              let tokenKey = Self.scopedKey(Self.sessionTokenKey, forOrigin: normalized),
              let csrfKey = Self.scopedKey(Self.csrfTokenKey, forOrigin: normalized) else {
            return OriginCredentials(bearerToken: nil, csrfToken: nil)
        }
        let token = try? readSecret(key: tokenKey)
        let csrf = try? readSecret(key: csrfKey)
        return OriginCredentials(bearerToken: token, csrfToken: csrf)
    }

    func readActiveBackendOrigin() -> String? {
        guard let raw = try? readSecret(key: Self.activeOriginKey) else { return nil }
        return Self.normalizeStrictHTTPSOrigin(raw)
    }

    func storeActiveBackendOrigin(_ origin: String) throws {
        guard let normalized = Self.normalizeStrictHTTPSOrigin(origin) else {
            throw KeychainError.invalidOrigin
        }
        try storeSecret(key: Self.activeOriginKey, value: normalized)
    }

    /// Explicitly removes credentials for a single origin (call ONLY on explicit logout or profile deletion, never on server switch).
    func purgeOrigin(_ origin: String) throws {
        if let tokenKey = Self.scopedKey(Self.sessionTokenKey, forOrigin: origin) {
            try deleteSecret(key: tokenKey)
        }
        if let csrfKey = Self.scopedKey(Self.csrfTokenKey, forOrigin: origin) {
            try deleteSecret(key: csrfKey)
        }
        // Also delete any legacy unscoped keys so they can never leak to another origin.
        try deleteSecret(key: Self.sessionTokenKey)
        try deleteSecret(key: Self.csrfTokenKey)
    }

    func storeSecret(key: String, value: String) throws {
        guard let data = value.data(using: .utf8) else {
            throw KeychainError.invalidEncoding
        }

        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        ]

        let attributes: [String: Any] = [
            kSecValueData as String: data,
            kSecAttrAccessible as String: kSecAttrAccessibleWhenUnlockedThisDeviceOnly,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        ]

        let updateStatus = SecItemUpdate(query as CFDictionary, attributes as CFDictionary)
        if updateStatus == errSecItemNotFound {
            var addQuery = query
            addQuery[kSecValueData as String] = data
            addQuery[kSecAttrAccessible as String] = kSecAttrAccessibleWhenUnlockedThisDeviceOnly
            let addStatus = SecItemAdd(addQuery as CFDictionary, nil)
            guard addStatus == errSecSuccess else {
                throw KeychainError.unhandledStatus(addStatus)
            }
        } else if updateStatus != errSecSuccess {
            throw KeychainError.unhandledStatus(updateStatus)
        }
    }

    func readSecret(key: String) throws -> String? {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
            kSecReturnData as String: kCFBooleanTrue as Any,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]

        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecItemNotFound {
            return nil
        }
        guard status == errSecSuccess else {
            throw KeychainError.unhandledStatus(status)
        }
        guard let data = item as? Data,
              let decoded = String(data: data, encoding: .utf8) else {
            throw KeychainError.invalidEncoding
        }
        return decoded
    }

    func deleteSecret(key: String) throws {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: key,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        ]
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError.unhandledStatus(status)
        }
    }

    func purgeAll() throws {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrSynchronizable as String: kCFBooleanFalse as Any,
        ]
        let status = SecItemDelete(query as CFDictionary)
        guard status == errSecSuccess || status == errSecItemNotFound else {
            throw KeychainError.unhandledStatus(status)
        }
    }
}
