import Foundation
import CryptoKit

/// Immutable session & scope identity snapshot captured at iOS file-picker selection time.
/// Must match Rust `client_app_ios::AttachmentOperationSnapshot` (`camelCase` JSON).
struct AttachmentOperationSnapshot: Codable, Equatable {
    let sessionInstanceId: UInt64
    let transportInstanceId: UInt64
    let sessionEpoch: UInt64
    let revocationEpoch: UInt64
    let backendOrigin: String
    let principalIdentity: String?
    let workspaceScope: String
    let draftIdentity: String
    let attachmentOperationId: UInt64

    /// Verifies that every identity and scope field matches `live` (except `attachmentOperationId`).
    func matchesScope(of live: AttachmentOperationSnapshot) -> Bool {
        return sessionInstanceId == live.sessionInstanceId
            && transportInstanceId == live.transportInstanceId
            && sessionEpoch == live.sessionEpoch
            && revocationEpoch == live.revocationEpoch
            && backendOrigin == live.backendOrigin
            && principalIdentity == live.principalIdentity
            && workspaceScope == live.workspaceScope
            && draftIdentity == live.draftIdentity
    }

    func toDictionary() -> [String: Any] {
        var dict: [String: Any] = [
            "sessionInstanceId": sessionInstanceId,
            "transportInstanceId": transportInstanceId,
            "sessionEpoch": sessionEpoch,
            "revocationEpoch": revocationEpoch,
            "backendOrigin": backendOrigin,
            "workspaceScope": workspaceScope,
            "draftIdentity": draftIdentity,
            "attachmentOperationId": attachmentOperationId,
        ]
        if let principalIdentity {
            dict["principalIdentity"] = principalIdentity
        }
        return dict
    }
}

/// Result of single-pass 64 KiB streaming staging + incremental SHA-256 computation.
struct StagedAttachmentPayload {
    let operationId: UInt64
    let localId: String
    let stagedURL: URL
    let totalBytes: UInt64
    let totalSha256: String
    let chunkSize: Int
    let chunkSha256s: [String]
}

/// Dedicated app-managed staging store for temporary iOS attachment upload files.
///
/// Security & lifecycle invariants (F1-02):
/// - Isolates all staged files inside `<tmp>/aiagent-attachment-staging/` (`0700`, excluded from backup).
/// - Uses random/non-reused `op-<operationId>-<uuid>.staged` filenames (NEVER user-supplied filenames).
/// - Streams directly from the security-scoped picker URL in 64 KiB buffers, computing total SHA-256
///   and per-chunk SHA-256s in a single pass while enforcing the 25 MiB hard cap.
/// - Guards against TOCTOU on chunk reads: verifies regular file (rejects symlinks), verifies containment
///   inside the dedicated staging directory, verifies exact length, and verifies per-chunk SHA-256.
/// - Guarantees deterministic cleanup on normal completion, read/hash/JSON/FFI/upload errors,
///   cancellation, logout, origin switch, session destroy, background interruption, app termination,
///   and orphan sweep on next app launch after crash.
final class AttachmentStagingStore {
    static let stagingSubdirectoryName = "aiagent-attachment-staging"
    static let streamBufferBytes: Int = 64 * 1024
    static let maxAttachmentBytes: UInt64 = 25 * 1024 * 1024
    static let maxChunkBytes: Int = 2 * 1024 * 1024

    enum StagingError: Error {
        case directoryCreationFailed
        case fileOpenFailed
        case emptyFile
        case exceedsMaxSize
        case fencedOutDuringStaging
        case ioError(String)
        case toctouViolation(String)
    }

    private let lock = NSLock()
    private let stagingDirectory: URL
    private var activeFilesByOpId: [UInt64: URL] = [:]
    private var activeOpIdByLocalId: [String: UInt64] = [:]
    private var activeOpIdByPath: [String: UInt64] = [:]

    init(baseTempDirectory: URL = FileManager.default.temporaryDirectory) {
        self.stagingDirectory = baseTempDirectory
            .appendingPathComponent(Self.stagingSubdirectoryName, isDirectory: true)
            .standardizedFileURL
    }

    var stagingDirectoryPath: String {
        stagingDirectory.path
    }

    /// Removes any orphaned staged files left behind in the dedicated staging subdirectory
    /// from a previous process crash or force-kill. Called on app/bridge launch.
    @discardableResult
    func sweepOrphansOnLaunch() -> Int {
        let fm = FileManager.default
        guard fm.fileExists(atPath: stagingDirectory.path) else { return 0 }
        guard let entries = try? fm.contentsOfDirectory(
            at: stagingDirectory,
            includingPropertiesForKeys: nil,
            options: []
        ) else {
            return 0
        }
        var removed = 0
        for url in entries {
            if (try? fm.removeItem(at: url)) != nil {
                removed += 1
            }
        }
        return removed
    }

    /// Ensures the dedicated staging directory exists with owner-only `0700` permissions
    /// and `isExcludedFromBackup = true`.
    private func ensureStagingDirectory() throws {
        let fm = FileManager.default
        if let attrs = try? fm.attributesOfItem(atPath: stagingDirectory.path),
           let ftype = attrs[.type] as? FileAttributeType,
           ftype == .typeSymbolicLink {
            try? fm.removeItem(at: stagingDirectory)
        }
        if !fm.fileExists(atPath: stagingDirectory.path) {
            do {
                try fm.createDirectory(
                    at: stagingDirectory,
                    withIntermediateDirectories: true,
                    attributes: [.posixPermissions: 0o700]
                )
            } catch {
                throw StagingError.directoryCreationFailed
            }
        } else {
            try? fm.setAttributes([.posixPermissions: 0o700], ofItemAtPath: stagingDirectory.path)
        }
        var resourceValues = URLResourceValues()
        resourceValues.isExcludedFromBackup = true
        var mutableDir = stagingDirectory
        try? mutableDir.setResourceValues(resourceValues)
    }

    /// Streams `sourceURL` into a dedicated staging file in 64 KiB chunks in a single pass,
    /// computing total SHA-256 and per-chunk SHA-256 digests without loading the whole file
    /// into RAM or copying it multiple times.
    ///
    /// Calls `isStillValid()` at every 64 KiB boundary so logout, origin switch, backgrounding,
    /// or scope change aborts immediately and deletes the partial staged file fail-closed.
    func stageStreaming(
        from sourceURL: URL,
        operationId: UInt64,
        localId: String,
        chunkSize: Int,
        isStillValid: () -> Bool
    ) throws -> StagedAttachmentPayload {
        guard isStillValid() else {
            throw StagingError.fencedOutDuringStaging
        }
        try ensureStagingDirectory()

        // Never trust user-supplied filenames for filesystem path construction.
        let safeFileName = "op-\(operationId)-\(UUID().uuidString).staged"
        let stagedURL = stagingDirectory.appendingPathComponent(safeFileName, isDirectory: false).standardizedFileURL

        guard stagedURL.path.hasPrefix(stagingDirectory.path + "/") else {
            throw StagingError.directoryCreationFailed
        }

        let fm = FileManager.default
        if fm.fileExists(atPath: stagedURL.path) {
            try? fm.removeItem(at: stagedURL)
        }
        guard fm.createFile(
            atPath: stagedURL.path,
            contents: nil,
            attributes: [.posixPermissions: 0o600]
        ) else {
            throw StagingError.directoryCreationFailed
        }

        registerActiveFile(operationId: operationId, localId: localId, url: stagedURL)

        var committed = false
        defer {
            if !committed {
                cleanup(operationId: operationId)
            }
        }

        guard let reader = try? FileHandle(forReadingFrom: sourceURL),
              let writer = try? FileHandle(forWritingTo: stagedURL) else {
            throw StagingError.fileOpenFailed
        }
        defer {
            try? reader.close()
            try? writer.close()
        }

        let effectiveChunkSize = max(1, min(chunkSize, Self.maxChunkBytes))
        var totalHasher = SHA256()
        var chunkHasher = SHA256()
        var chunkBytesFilled = 0
        var chunkDigests: [String] = []
        var totalBytes: UInt64 = 0

        while true {
            guard isStillValid() else {
                throw StagingError.fencedOutDuringStaging
            }
            let slice: Data
            do {
                guard let readData = try reader.read(upToCount: Self.streamBufferBytes), !readData.isEmpty else {
                    break
                }
                slice = readData
            } catch {
                throw StagingError.ioError("read_failed")
            }

            totalBytes &+= UInt64(slice.count)
            if totalBytes > Self.maxAttachmentBytes {
                throw StagingError.exceedsMaxSize
            }

            do {
                try writer.write(contentsOf: slice)
            } catch {
                throw StagingError.ioError("write_failed")
            }

            totalHasher.update(data: slice)

            var cursor = slice.startIndex
            while cursor < slice.endIndex {
                let remainingInChunk = effectiveChunkSize - chunkBytesFilled
                let take = min(remainingInChunk, slice.distance(from: cursor, to: slice.endIndex))
                let nextCursor = slice.index(cursor, offsetBy: take)
                chunkHasher.update(data: slice[cursor..<nextCursor])
                chunkBytesFilled += take
                cursor = nextCursor

                if chunkBytesFilled == effectiveChunkSize {
                    let digest = chunkHasher.finalize().map { String(format: "%02x", $0) }.joined()
                    chunkDigests.append(digest)
                    chunkHasher = SHA256()
                    chunkBytesFilled = 0
                }
            }
        }

        if totalBytes == 0 {
            throw StagingError.emptyFile
        }
        if chunkBytesFilled > 0 {
            let digest = chunkHasher.finalize().map { String(format: "%02x", $0) }.joined()
            chunkDigests.append(digest)
        }

        guard isStillValid() else {
            throw StagingError.fencedOutDuringStaging
        }

        let totalSha = totalHasher.finalize().map { String(format: "%02x", $0) }.joined()
        committed = true
        return StagedAttachmentPayload(
            operationId: operationId,
            localId: localId,
            stagedURL: stagedURL,
            totalBytes: totalBytes,
            totalSha256: totalSha,
            chunkSize: effectiveChunkSize,
            chunkSha256s: chunkDigests
        )
    }

    /// Reads a file slice for upload while guarding against TOCTOU:
    /// - Rejects symlinks and non-regular files
    /// - Verifies file resides inside the dedicated staging directory
    /// - Streams in 64 KiB chunks and verifies exact length and `expectedChunkSha256` (when provided)
    static func readVerifiedChunkSlice(
        path: String,
        offset: UInt64,
        length: Int,
        expectedChunkSha256: String?,
        stagingDirectoryPath: String? = nil
    ) -> Data? {
        guard length > 0, length <= maxChunkBytes else { return nil }
        let fileURL = URL(fileURLWithPath: path).standardizedFileURL

        if let stagingDir = stagingDirectoryPath {
            let normalizedDir = URL(fileURLWithPath: stagingDir).standardizedFileURL.path
            guard fileURL.path.hasPrefix(normalizedDir + "/") else {
                return nil
            }
        }

        let fm = FileManager.default
        guard let attrs = try? fm.attributesOfItem(atPath: fileURL.path),
              let fileType = attrs[.type] as? FileAttributeType,
              fileType == .typeRegular,
              let fileSizeNum = attrs[.size] as? NSNumber else {
            return nil
        }
        let fileSize = fileSizeNum.uint64Value
        guard fileSize > 0, fileSize <= maxAttachmentBytes else { return nil }
        guard offset <= fileSize, UInt64(length) <= fileSize - offset else { return nil }

        guard let handle = try? FileHandle(forReadingFrom: fileURL) else { return nil }
        defer { try? handle.close() }

        do {
            try handle.seek(toOffset: offset)
            var out = Data()
            out.reserveCapacity(length)
            var hasher = SHA256()
            var remaining = length
            while remaining > 0 {
                let toRead = min(remaining, streamBufferBytes)
                guard let piece = try handle.read(upToCount: toRead), !piece.isEmpty else {
                    return nil
                }
                out.append(piece)
                hasher.update(data: piece)
                remaining -= piece.count
            }
            guard out.count == length else { return nil }
            if let expected = expectedChunkSha256?.trimmingCharacters(in: .whitespacesAndNewlines),
               !expected.isEmpty {
                let actual = hasher.finalize().map { String(format: "%02x", $0) }.joined()
                if actual.lowercased() != expected.lowercased() {
                    return nil
                }
            }
            return out
        } catch {
            return nil
        }
    }

    func cleanup(operationId: UInt64) {
        lock.lock()
        let url = activeFilesByOpId.removeValue(forKey: operationId)
        if let url {
            activeOpIdByPath.removeValue(forKey: url.path)
        }
        activeOpIdByLocalId = activeOpIdByLocalId.filter { $0.value != operationId }
        lock.unlock()

        if let url {
            try? FileManager.default.removeItem(at: url)
        }
    }

    func cleanup(localId: String) {
        lock.lock()
        let opId = activeOpIdByLocalId.removeValue(forKey: localId)
        let url = opId.flatMap { activeFilesByOpId.removeValue(forKey: $0) }
        if let url {
            activeOpIdByPath.removeValue(forKey: url.path)
        }
        lock.unlock()

        if let url {
            try? FileManager.default.removeItem(at: url)
        }
    }

    func cleanup(filePath: String) {
        lock.lock()
        if let opId = activeOpIdByPath.removeValue(forKey: filePath) {
            activeFilesByOpId.removeValue(forKey: opId)
            activeOpIdByLocalId = activeOpIdByLocalId.filter { $0.value != opId }
        }
        lock.unlock()

        let url = URL(fileURLWithPath: filePath).standardizedFileURL
        if url.path.hasPrefix(stagingDirectory.path + "/") {
            try? FileManager.default.removeItem(at: url)
        }
    }

    /// Deterministically deletes all currently tracked staged attachment files.
    func cleanupAllActive(reason: String) {
        let _ = reason
        lock.lock()
        let urls = Array(activeFilesByOpId.values)
        activeFilesByOpId.removeAll()
        activeOpIdByLocalId.removeAll()
        activeOpIdByPath.removeAll()
        lock.unlock()

        for url in urls {
            try? FileManager.default.removeItem(at: url)
        }
    }

    private func registerActiveFile(operationId: UInt64, localId: String, url: URL) {
        lock.lock()
        activeFilesByOpId[operationId] = url
        activeOpIdByLocalId[localId] = operationId
        activeOpIdByPath[url.path] = operationId
        lock.unlock()
    }
}
