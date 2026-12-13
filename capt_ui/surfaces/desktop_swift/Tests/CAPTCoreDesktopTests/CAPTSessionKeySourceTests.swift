import XCTest
@testable import CAPTCoreDesktop

final class CAPTSessionKeySourceTests: XCTestCase {
    private struct Sentinel: CAPTSessionKeyProviding {
        func keyData() throws -> Data { Data(repeating: 0x4b, count: 32) }
    }

    private let key = Data(repeating: 0x11, count: 32).base64EncodedString()

    func testProductionLaunchAlwaysUsesKeychainProvider() throws {
        // No state-dir override: the env key is ignored, the Keychain provider is used.
        let provider = CAPTSessionKeySource.provider(
            environment: [CAPTSessionKeySource.environmentKey: key], keychain: Sentinel())
        XCTAssertEqual(try provider.keyData(), Data(repeating: 0x4b, count: 32))
        let empty = CAPTSessionKeySource.provider(
            environment: ["CAPT_STATE_DIR": "", CAPTSessionKeySource.environmentKey: key], keychain: Sentinel())
        XCTAssertEqual(try empty.keyData(), Data(repeating: 0x4b, count: 32))
    }

    func testScratchProfileUsesSuppliedKeyAndNeverTheKeychain() throws {
        let provider = CAPTSessionKeySource.provider(
            environment: ["CAPT_STATE_DIR": "/tmp/scratch", CAPTSessionKeySource.environmentKey: key],
            keychain: { XCTFail("Keychain must not be consulted"); return Sentinel() }())
        XCTAssertEqual(try provider.keyData(), Data(repeating: 0x11, count: 32))
    }

    func testMalformedScratchKeyFailsClosed() {
        for bad in ["not base64", Data(repeating: 1, count: 16).base64EncodedString()] {
            let provider = CAPTSessionKeySource.provider(
                environment: ["CAPT_STATE_DIR": "/tmp/scratch", CAPTSessionKeySource.environmentKey: bad],
                keychain: Sentinel())
            XCTAssertThrowsError(try provider.keyData())
        }
    }

    func testScratchKeyRoundTripsTheEncryptedSessionStore() throws {
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent(UUID().uuidString)
        defer { try? FileManager.default.removeItem(at: dir) }
        let store = CAPTEncryptedSessionStore(
            fileURL: dir.appendingPathComponent("classic_native_sessions.enc"),
            keyProvider: CAPTSessionKeySource.provider(
                environment: ["CAPT_STATE_DIR": dir.path, CAPTSessionKeySource.environmentKey: key],
                keychain: Sentinel()))
        XCTAssertEqual(try store.load().count, 0)
        try store.save([])
        XCTAssertEqual(try store.load().count, 0)
    }
}
