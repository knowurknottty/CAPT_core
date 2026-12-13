import Foundation
import CryptoKit
import Security

public struct CAPTNativeSession: Identifiable, Codable, Equatable, Sendable {
    public let id: UUID
    public var missionID: String?
    public var title: String
    public let createdAt: Date
    public var updatedAt: Date
    public var messages: [CAPTChatMessage]
    public var provider: String
    public var model: String
    public var targetRoot: String
    // Nil means cohorts disabled. Optional for lossless decoding of older sessions.
    public var cohortVessels: Int?
    public var councilReview: CAPTCouncilReview?
    // Stable PI attempt identity persisted before network dispatch.
    // Nil for older encrypted chat sessions.
    public var piRequestID: String?
    // Local quarantine attachments, never implicit model/provider inputs.
    // Optional to preserve decoding of legacy encrypted sessions.
    public var attachments: [CAPTNativeAttachment]?
    // Media approval references are persisted for read-only reattachment.
    public var mediaApprovalRequestID: String?
    public var mediaDriverRunID: String?
    // Upload ID retained when a second, distinct model-consumption approval
    // replaces the active media approval in this chat.
    public var mediaUploadedDriverRunID: String?
    public var mediaManifestDigest: String?
    public var promptProposal: CAPTPromptProposal?
    public var pendingApproval: CAPTPendingApproval?
    public var verificationDriverRunID: String?
    /// Council P0-2: last authoritative runtime confirmation (optional, so
    /// caches written before this field still decode).
    public var proposalAuthority: CAPTProposalAuthority?

    public init(
        id: UUID = UUID(), missionID: String? = nil, title: String,
        createdAt: Date = Date(), updatedAt: Date = Date(),
        messages: [CAPTChatMessage] = [], provider: String,
        model: String, targetRoot: String, cohortVessels: Int? = nil,
        promptProposal: CAPTPromptProposal? = nil,
        pendingApproval: CAPTPendingApproval? = nil, verificationDriverRunID: String? = nil
    ) {
        self.id = id
        self.missionID = missionID
        self.title = title
        self.createdAt = createdAt
        self.updatedAt = updatedAt
        self.messages = messages
        self.provider = provider
        self.model = model
        self.targetRoot = targetRoot
        self.cohortVessels = cohortVessels
        self.councilReview = nil
        self.piRequestID = nil
        self.attachments = nil
        self.mediaApprovalRequestID = nil
        self.mediaDriverRunID = nil
        self.mediaUploadedDriverRunID = nil
        self.promptProposal = promptProposal
        self.pendingApproval = pendingApproval
        self.verificationDriverRunID = verificationDriverRunID
    }
}

public protocol CAPTSessionKeyProviding: Sendable {
    func keyData() throws -> Data
}

public enum CAPTSessionStoreError: Error {
    case keychain(OSStatus)
    case invalidKey
    case malformedCiphertext
}

public struct CAPTKeychainSessionKeyProvider: CAPTSessionKeyProviding {
    private let service: String
    private let account: String

    public init(
        service: String = "com.inversionlabs.capt.native-session-cache",
        account: String = "signed-session-key-v1"
    ) {
        self.service = service
        self.account = account
    }

    public func keyData() throws -> Data {
        let query: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecReturnData as String: true,
            kSecMatchLimit as String: kSecMatchLimitOne,
        ]
        var item: CFTypeRef?
        let status = SecItemCopyMatching(query as CFDictionary, &item)
        if status == errSecSuccess, let data = item as? Data {
            guard data.count == 32 else { throw CAPTSessionStoreError.invalidKey }
            return data
        }
        guard status == errSecItemNotFound else {
            throw CAPTSessionStoreError.keychain(status)
        }
        return try createKey()
    }

    private func createKey() throws -> Data {
        var bytes = [UInt8](repeating: 0, count: 32)
        let randomStatus = SecRandomCopyBytes(kSecRandomDefault, bytes.count, &bytes)
        guard randomStatus == errSecSuccess else {
            throw CAPTSessionStoreError.keychain(randomStatus)
        }
        let data = Data(bytes)
        let add: [String: Any] = [
            kSecClass as String: kSecClassGenericPassword,
            kSecAttrService as String: service,
            kSecAttrAccount as String: account,
            kSecAttrAccessible as String: kSecAttrAccessibleAfterFirstUnlockThisDeviceOnly,
            kSecValueData as String: data,
        ]
        let status = SecItemAdd(add as CFDictionary, nil)
        guard status == errSecSuccess else {
            throw CAPTSessionStoreError.keychain(status)
        }
        return data
    }
}

public final class CAPTEncryptedSessionStore: @unchecked Sendable {
    public let fileURL: URL
    private let keyProvider: any CAPTSessionKeyProviding

    public init(
        fileURL: URL = CAPTEncryptedSessionStore.defaultFileURL(),
        keyProvider: any CAPTSessionKeyProviding = CAPTKeychainSessionKeyProvider()
    ) {
        self.fileURL = fileURL
        self.keyProvider = keyProvider
    }

    public static func defaultFileURL() -> URL {
        defaultFileURL(profile: CAPTRuntimeProfile.current())
    }

    public static func defaultFileURL(profile: CAPTRuntimeProfile) -> URL {
        URL(fileURLWithPath: profile.stateDirectory)
            .appendingPathComponent("ui", isDirectory: true)
            .appendingPathComponent("classic_native_sessions.enc")
    }

    public func load() throws -> [CAPTNativeSession] {
        if FileManager.default.fileExists(atPath: fileURL.path) {
            let decoded = try decodeSessions(at: fileURL)
            let (migrated, changed) = Self.migrateLegacyRuntimeReceiptMessages(decoded)
            if changed { try save(migrated) }
            return migrated
        }
        guard fileURL.lastPathComponent == "classic_native_sessions.enc" else { return [] }

        let legacyURL = fileURL.deletingLastPathComponent()
            .appendingPathComponent("native_sessions.enc")
        guard FileManager.default.fileExists(atPath: legacyURL.path) else { return [] }

        var migrated = try decodeSessions(at: legacyURL)
        let now = Date()
        for index in migrated.indices {
            guard let pending = migrated[index].pendingApproval else { continue }
            switch pending.validity(at: now) {
            case .valid:
                continue
            case .expired, .unknown:
                migrated[index].pendingApproval = nil
                migrated[index].updatedAt = now
            }
        }
        migrated = Self.migrateLegacyRuntimeReceiptMessages(migrated).sessions
        try save(migrated)
        return migrated
    }

    private static func migrateLegacyRuntimeReceiptMessages(
        _ sessions: [CAPTNativeSession]
    ) -> (sessions: [CAPTNativeSession], changed: Bool) {
        var migrated = sessions
        var changed = false
        for sessionIndex in migrated.indices {
            for messageIndex in migrated[sessionIndex].messages.indices {
                let message = migrated[sessionIndex].messages[messageIndex]
                guard message.role == .assistant,
                      let summary = legacyRuntimeObservationSummary(message.text) else { continue }
                migrated[sessionIndex].messages[messageIndex] = CAPTChatMessage(
                    id: message.id,
                    role: message.role,
                    text: summary,
                    timestamp: message.timestamp,
                    authorityState: message.authorityState,
                    executionDetailsJSON: message.text
                )
                changed = true
            }
        }
        return (migrated, changed)
    }

    private static func legacyRuntimeObservationSummary(_ text: String) -> String? {
        guard let data = text.data(using: .utf8),
              let receipt = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let status = receipt["status"] as? String,
              ["accepted", "idempotent"].contains(status.lowercased()),
              receipt["classification"] is String,
              let commandID = receipt["commandId"] as? String, commandID.hasPrefix("cmd-"),
              let sessionID = receipt["sessionId"] as? String, sessionID.hasPrefix("sess-"),
              let result = receipt["result"] as? [String: Any],
              let driverRunID = result["driverRunId"] as? String, !driverRunID.isEmpty,
              let observations = result["observations"] as? [[String: Any]],
              let summary = observations.first?["summary"] as? String else { return nil }
        let trimmed = summary.trimmingCharacters(in: .whitespacesAndNewlines)
        return trimmed.isEmpty ? nil : trimmed
    }

    private func decodeSessions(at url: URL) throws -> [CAPTNativeSession] {
        let combined = try Data(contentsOf: url)
        let keyData = try keyProvider.keyData()
        guard keyData.count == 32 else { throw CAPTSessionStoreError.invalidKey }
        do {
            let box = try AES.GCM.SealedBox(combined: combined)
            let clear = try AES.GCM.open(box, using: SymmetricKey(data: keyData))
            return try JSONDecoder().decode([CAPTNativeSession].self, from: clear)
        } catch let error as CAPTSessionStoreError {
            throw error
        } catch {
            throw CAPTSessionStoreError.malformedCiphertext
        }
    }

    public func save(_ sessions: [CAPTNativeSession]) throws {
        let directory = fileURL.deletingLastPathComponent()
        try FileManager.default.createDirectory(
            at: directory, withIntermediateDirectories: true,
            attributes: [.posixPermissions: 0o700]
        )
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o700], ofItemAtPath: directory.path
        )
        let clear = try JSONEncoder().encode(sessions)
        let keyData = try keyProvider.keyData()
        guard keyData.count == 32 else { throw CAPTSessionStoreError.invalidKey }
        let sealed = try AES.GCM.seal(clear, using: SymmetricKey(data: keyData))
        guard let combined = sealed.combined else {
            throw CAPTSessionStoreError.malformedCiphertext
        }
        try combined.write(to: fileURL, options: .atomic)
        try FileManager.default.setAttributes(
            [.posixPermissions: 0o600], ofItemAtPath: fileURL.path
        )
    }
}
