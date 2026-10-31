import Foundation
import XCTest
@testable import CAPTCoreDesktop

final class CAPTProviderNetworkPolicyTests: XCTestCase {
    func testOpenRouterCannotUseLocalOnlyWithDefaultSettings() {
        let settings = CAPTExecutionAuthoritySettings.default
        XCTAssertEqual(settings.providerNetwork, .localOnly)
        XCTAssertEqual(settings.effectiveProviderNetwork(for: "openrouter"), .remoteAllowed)
        XCTAssertEqual(settings.effectiveProviderNetwork(for: " OpenRouter "), .remoteAllowed)
    }

    func testRemotePromptCompilationRequiresExplicitOptInAndEffectiveRemoteTransport() {
        var settings = CAPTExecutionAuthoritySettings.default
        XCTAssertFalse(settings.permitsRemotePromptCompilation(for: "openrouter"))
        settings.remotePromptCompilationAllowed = true
        XCTAssertTrue(settings.permitsRemotePromptCompilation(for: "openrouter"))
        XCTAssertTrue(settings.permitsRemotePromptCompilation(for: " OpenRouter "))
        XCTAssertFalse(settings.permitsRemotePromptCompilation(for: "ollama"))
        settings.providerNetwork = .remoteAllowed
        XCTAssertTrue(settings.permitsRemotePromptCompilation(for: "ollama"))
        settings.remotePromptCompilationAllowed = false
        XCTAssertFalse(settings.permitsRemotePromptCompilation(for: "openrouter"))
    }

    func testLocalProviderRetainsExplicitLocalOnly() {
        let settings = CAPTExecutionAuthoritySettings.default
        XCTAssertEqual(settings.effectiveProviderNetwork(for: "ollama"), .localOnly)
        XCTAssertEqual(settings.effectiveProviderNetwork(for: "llama.cpp"), .localOnly)
    }
}
