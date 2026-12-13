import Foundation
import XCTest
@testable import CAPTCoreDesktop

/// Dogfood R1 toggle seat: the native OpenRouter / remote Prompt Intelligence control.
/// Requirements under test:
///  R1 the network picker shows the SAVED permission, not the OpenRouter execution override;
///  R2 remote compilation needs the saved remote permission AND the explicit checkbox;
///  R3 choosing Local-only clears the compiler opt-in (and re-widening does not restore it);
///  R4 the existing execution-route policy (OpenRouter executes remotely) is unchanged.
final class CAPTRemoteCompilerToggleTests: XCTestCase {
    private func settings(
        network: CAPTProviderNetworkPolicy,
        optIn: Bool
    ) -> CAPTExecutionAuthoritySettings {
        var value = CAPTExecutionAuthoritySettings.default
        value.providerNetwork = network
        value.remotePromptCompilationAllowed = optIn
        return value
    }

    // R1: the saved value stays readable and distinct from the effective execution route.
    func testSavedPermissionIsDistinctFromOpenRouterExecutionRoute() {
        let saved = settings(network: .localOnly, optIn: false)
        XCTAssertEqual(saved.providerNetwork, .localOnly, "picker binds to the saved permission")
        XCTAssertEqual(saved.effectiveProviderNetwork(for: "openrouter"), .remoteAllowed)
        XCTAssertFalse(saved.remotePromptCompilationControlEnabled)
    }

    // R2: both conditions are required; neither alone authorizes remote compilation.
    func testRemoteCompilationRequiresSavedPermissionAndCheckbox() {
        XCTAssertFalse(settings(network: .localOnly, optIn: false).remoteCompilationAuthorized)
        XCTAssertFalse(settings(network: .remoteAllowed, optIn: false).remoteCompilationAuthorized)
        XCTAssertTrue(settings(network: .remoteAllowed, optIn: true).remoteCompilationAuthorized)
        // A stale local+opt-in state (e.g. a legacy store) must not authorize, even though
        // OpenRouter's execution route is remote.
        let stale = settings(network: .localOnly, optIn: true)
        XCTAssertEqual(stale.effectiveProviderNetwork(for: "openrouter"), .remoteAllowed)
        XCTAssertFalse(stale.remoteCompilationAuthorized)
    }

    func testCheckboxCannotBeEnabledWithoutSavedRemotePermission() {
        let local = settings(network: .localOnly, optIn: false)
        XCTAssertFalse(local.settingRemotePromptCompilation(true).remotePromptCompilationAllowed)
        XCTAssertFalse(local.settingRemotePromptCompilation(true).remoteCompilationAuthorized)
        let remote = settings(network: .remoteAllowed, optIn: false)
        XCTAssertTrue(remote.settingRemotePromptCompilation(true).remoteCompilationAuthorized)
        XCTAssertFalse(remote.settingRemotePromptCompilation(true)
            .settingRemotePromptCompilation(false).remoteCompilationAuthorized)
    }

    // R3: Local-only clears the opt-in; re-widening requires a new explicit checkbox.
    func testChoosingLocalOnlyClearsOptInAndRewideningDoesNotRestoreIt() {
        let enabled = settings(network: .remoteAllowed, optIn: true)
        XCTAssertTrue(enabled.remoteCompilationAuthorized)
        let narrowed = enabled.choosingProviderNetwork(.localOnly)
        XCTAssertEqual(narrowed.providerNetwork, .localOnly)
        XCTAssertFalse(narrowed.remotePromptCompilationAllowed)
        let rewidened = narrowed.choosingProviderNetwork(.remoteAllowed)
        XCTAssertEqual(rewidened.providerNetwork, .remoteAllowed)
        XCTAssertFalse(rewidened.remotePromptCompilationAllowed, "opt-in must not silently return")
        XCTAssertFalse(rewidened.remoteCompilationAuthorized)
    }

    func testChoosingRemoteKeepsUnrelatedAuthorityFields() {
        var base = settings(network: .localOnly, optIn: false)
        base.fileMutationAllowed = true
        base.shellAccessAllowed = true
        let widened = base.choosingProviderNetwork(.remoteAllowed)
        XCTAssertEqual(widened.fileMutationAllowed, true)
        XCTAssertEqual(widened.shellAccessAllowed, true)
        XCTAssertEqual(widened.filesystemScope, base.filesystemScope)
    }

    // Legacy persisted state (local + opt-in) is normalized on load.
    func testLegacyPersistedLocalOptInIsNormalizedOnDecode() throws {
        let stale = settings(network: .localOnly, optIn: true)
        let data = try JSONEncoder().encode(stale)
        let decoded = try JSONDecoder().decode(CAPTExecutionAuthoritySettings.self, from: data)
        XCTAssertTrue(decoded.remotePromptCompilationAllowed, "raw decode keeps the stored bit")
        XCTAssertFalse(decoded.normalized.remotePromptCompilationAllowed)
        XCTAssertEqual(decoded.normalized.providerNetwork, .localOnly)
        let kept = settings(network: .remoteAllowed, optIn: true)
        XCTAssertEqual(kept.normalized, kept, "normalization never widens or alters valid state")
    }

    // R4: execution-route policy is unchanged by any of the compiler controls.
    func testExecutionRoutePolicyUnchanged() {
        for network in CAPTProviderNetworkPolicy.allCases {
            for optIn in [false, true] {
                let value = settings(network: network, optIn: optIn)
                XCTAssertEqual(value.effectiveProviderNetwork(for: "openrouter"), .remoteAllowed)
                XCTAssertEqual(value.effectiveProviderNetwork(for: "ollama"), network)
                XCTAssertEqual(
                    value.choosingProviderNetwork(.localOnly).effectiveProviderNetwork(for: "openrouter"),
                    .remoteAllowed
                )
            }
        }
    }
}
