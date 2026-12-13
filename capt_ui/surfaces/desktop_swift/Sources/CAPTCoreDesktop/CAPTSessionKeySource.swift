import Foundation

/// A session-cache key supplied by the caller (scratch/test profiles only).
public struct CAPTFixedSessionKeyProvider: CAPTSessionKeyProviding {
    private let key: Data?

    public init(key: Data?) { self.key = key }

    public func keyData() throws -> Data {
        // A malformed override fails closed; it never falls back to the Keychain.
        guard let key, key.count == 32 else { throw CAPTSessionStoreError.invalidKey }
        return key
    }
}

/// Chooses where the native session cache key comes from.
///
/// Production launches always use the login Keychain. `CAPT_NATIVE_SESSION_KEY_B64`
/// (32 bytes, base64) is honoured only together with an explicit `CAPT_STATE_DIR`,
/// so an isolated scratch runtime (tests, operator walkthroughs, CI) never reads or
/// creates the operator's Keychain item. This mirrors the runtime's
/// `CAPT_STATE_KEY_B64` at-rest key override.
public enum CAPTSessionKeySource {
    public static let environmentKey = "CAPT_NATIVE_SESSION_KEY_B64"

    public static func provider(
        environment: [String: String] = ProcessInfo.processInfo.environment,
        keychain: @autoclosure () -> any CAPTSessionKeyProviding = CAPTKeychainSessionKeyProvider()
    ) -> any CAPTSessionKeyProviding {
        guard let raw = environment[environmentKey],
              let stateDirectory = environment["CAPT_STATE_DIR"], !stateDirectory.isEmpty else {
            return keychain()
        }
        let trimmed = raw.trimmingCharacters(in: .whitespacesAndNewlines)
        return CAPTFixedSessionKeyProvider(key: Data(base64Encoded: trimmed))
    }
}
