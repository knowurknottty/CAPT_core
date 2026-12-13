import XCTest
@testable import CAPTCoreDesktop

private struct FixedKey: CAPTSessionKeyProviding {
    func keyData() throws -> Data { Data(repeating: 0x5A, count: 32) }
}

/// Council P0-1 (target/provider/model conservation on first send, restart,
/// default change) and P0-2 (readiness only from authoritative state for the
/// current proposal, revision and connection generation).
final class CAPTTargetReadinessTests: XCTestCase {
    let defaultsA = CAPTNewChatDefaults(providerID: "ollama", modelID: "model-a", targetRoot: "/Users/op/CAPT_core")

    // MARK: P0-1

    func testFirstSendUsesVisibleSelectionBNotDefaultA() throws {
        let r = CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "scripted", visibleModel: "model-b", visibleTargetRoot: "/tmp/repo-b", defaults: defaultsA)
        let s = try r.get()
        XCTAssertEqual([s.providerID, s.modelID, s.targetRoot], ["scripted", "model-b", "/tmp/repo-b"])
        XCTAssertFalse(s.providerIsDefault || s.modelIsDefault || s.targetRootIsDefault)
    }

    func testDefaultAIsUsedOnlyWhenVisibleAndIsLabelledDefault() throws {
        let s = try CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "ollama", visibleModel: "model-a", visibleTargetRoot: "/Users/op/CAPT_core",
            defaults: defaultsA).get()
        XCTAssertTrue(s.providerIsDefault && s.modelIsDefault && s.targetRootIsDefault)
    }

    func testEmptyCoordinateIsRefusedNotDefaulted() {
        XCTAssertEqual(CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "scripted", visibleModel: "m", visibleTargetRoot: "  ", defaults: defaultsA),
            .failure(.missing("target root")))
        XCTAssertEqual(CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "", visibleModel: "m", visibleTargetRoot: "/r", defaults: defaultsA),
            .failure(.missing("provider")))
        XCTAssertEqual(CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "p", visibleModel: " ", visibleTargetRoot: "/r", defaults: defaultsA),
            .failure(.missing("model")))
    }

    func testRootIsPassedByteForByteNotTrimmedOrResolved() throws {
        let s = try CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "p", visibleModel: "m", visibleTargetRoot: "/tmp/repo-b/", defaults: defaultsA).get()
        XCTAssertEqual(s.targetRoot, "/tmp/repo-b/")  // the runtime refuses non-canonical; no silent fix-up
    }

    func testSelectionBAndOpenQuestionSurviveRestartWithChangedDefault() throws {
        let file = FileManager.default.temporaryDirectory
            .appendingPathComponent(UUID().uuidString, isDirectory: true).appendingPathComponent("s.enc")
        var ws = CAPTNativeChatWorkspace()
        let sel = try CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: "scripted", visibleModel: "model-b", visibleTargetRoot: "/tmp/repo-b", defaults: defaultsA).get()
        _ = ws.newChat(provider: sel.providerID, model: sel.modelID, targetRoot: sel.targetRoot)
        let id = try XCTUnwrap(ws.beginPrompt("make my app remember stuff", provider: sel.providerID,
                                              model: sel.modelID, targetRoot: sel.targetRoot))
        var value = CAPTPassControlsTests.stateDictionary(revision: 1, compilationStatus: "clarification_required",
                                                          session: CAPTPassControlsTests.session())
        value["targetRoot"] = "/tmp/repo-b"; value["provider"] = "scripted"; value["model"] = "model-b"
        ws.receiveProposal(try CAPTPromptProposal(dictionary: value), for: id, generation: "gen-1")
        XCTAssertNotNil(ws.session(id)?.promptProposal, "proposal for B must be adopted")
        try CAPTEncryptedSessionStore(fileURL: file, keyProvider: FixedKey()).save(ws.sessions)

        // "Restart": a new process loads the cache; the operator default is now C.
        let defaultsC = CAPTNewChatDefaults(providerID: "other", modelID: "model-c", targetRoot: "/Users/op/elsewhere")
        let restored = try CAPTEncryptedSessionStore(fileURL: file, keyProvider: FixedKey()).load()
        let ws2 = CAPTNativeChatWorkspace(sessions: restored, activeSessionID: id)
        let s = try XCTUnwrap(ws2.session(id))
        XCTAssertEqual([s.provider, s.model, s.targetRoot], ["scripted", "model-b", "/tmp/repo-b"])
        XCTAssertNotEqual(s.targetRoot, defaultsC.targetRoot)
        XCTAssertEqual(s.promptProposal?.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
        XCTAssertEqual(s.promptProposal?.proposalID, "pp-native-pass-1")
        // A new connection generation has not confirmed anything yet.
        XCTAssertEqual(ws2.proposalReadiness(for: id, generation: "gen-2"), .awaitingOperator("clarification_required"))
    }

    func testProposalForDifferentRootIsNotAdopted() throws {
        var ws = CAPTNativeChatWorkspace()
        _ = ws.newChat(provider: "scripted", model: "m", targetRoot: "/tmp/repo-b")
        let id = try XCTUnwrap(ws.beginPrompt("x", provider: "scripted", model: "m", targetRoot: "/tmp/repo-b"))
        var value = CAPTPassControlsTests.stateDictionary(revision: 1, compilationStatus: "ready_for_approval",
                                                          session: CAPTPassControlsTests.session(open: false))
        value["targetRoot"] = "/Users/op/CAPT_core"; value["provider"] = "scripted"; value["model"] = "m"
        ws.receiveProposal(try CAPTPromptProposal(dictionary: value), for: id, generation: "g")
        XCTAssertNil(ws.session(id)?.promptProposal)
    }

    // MARK: P0-2

    private func workspace(status: String, revision: Int = 2, generation: String? = "g1") throws -> (CAPTNativeChatWorkspace, UUID) {
        var ws = CAPTNativeChatWorkspace()
        _ = ws.newChat(provider: "scripted", model: "m", targetRoot: "/repo")
        let id = try XCTUnwrap(ws.beginPrompt("x", provider: "scripted", model: "m", targetRoot: "/repo"))
        let p = try CAPTPromptProposal(dictionary: CAPTPassControlsTests.stateDictionary(
            revision: revision, compilationStatus: status, session: CAPTPassControlsTests.session(open: false)))
        ws.receiveProposal(p, for: id, generation: generation)
        return (ws, id)
    }

    private func snapshot(_ status: String, _ revision: Int, digest: String = "sha256:p") throws -> CAPTPromptProposal {
        var v = CAPTPassControlsTests.stateDictionary(revision: revision, compilationStatus: status,
                                                      session: CAPTPassControlsTests.session(open: false))
        v["proposedPromptDigest"] = digest
        return try CAPTPromptProposal(dictionary: v)
    }

    func testDistinctNonActionableStates() throws {
        for (status, expected) in [("refused", CAPTProposalReadiness.refused), ("blocked", .blocked),
                                   ("draft_generated", .draft), ("compiler_unavailable", .unavailable)] {
            let (ws, id) = try workspace(status: status)
            let r = ws.proposalReadiness(for: id, generation: "g1")
            XCTAssertEqual(r, expected); XCTAssertFalse(r.isActionable)
        }
        var noStatus = CAPTPassControlsTests.stateDictionary(revision: 1, compilationStatus: "x",
                                                             session: CAPTPassControlsTests.session(open: false))
        noStatus.removeValue(forKey: "compilationStatus"); noStatus["status"] = "accepted"
        if case .missing = CAPTProposalReadinessResolver.classify(
            proposal: try CAPTPromptProposal(dictionary: noStatus), authority: nil, generation: "g1") {} else {
            XCTFail("receipt-shaped status must classify as missing")
        }
        XCTAssertEqual(CAPTProposalReadinessResolver.classify(proposal: nil, authority: nil, generation: "g"),
                       .missing("No proposal is recorded for this chat."))
        let labels = Set([CAPTProposalReadiness.refused, .missing("a"), .indeterminate("b"), .blocked].map(\.label))
        XCTAssertEqual(labels.count, 4, "missing, refused, blocked and indeterminate must read differently")
    }

    func testReadyOnlyForCurrentGenerationAndRevision() throws {
        let (ws, id) = try workspace(status: "ready_for_approval")
        XCTAssertEqual(ws.proposalReadiness(for: id, generation: "g1"), .ready)
        if case .indeterminate = ws.proposalReadiness(for: id, generation: "g2") {} else { XCTFail("new connection") }
        if case .indeterminate = ws.proposalReadiness(for: id, generation: nil) {} else { XCTFail("disconnected") }
        let (unconfirmed, uid) = try workspace(status: "ready_for_approval", generation: nil)
        XCTAssertFalse(unconfirmed.proposalReadiness(for: uid, generation: "g1").isActionable)
    }

    func testDelayedOlderReadyCannotReopenNewerRefused() throws {
        var (ws, id) = try workspace(status: "ready_for_approval", revision: 2)
        XCTAssertTrue(ws.refreshProposal(try snapshot("refused", 3), for: id, generation: "g1", currentGeneration: "g1"))
        XCTAssertFalse(ws.refreshProposal(try snapshot("ready_for_approval", 2), for: id, generation: "g1", currentGeneration: "g1"))
        XCTAssertEqual(ws.session(id)?.promptProposal?.status, "refused")
        XCTAssertEqual(ws.proposalReadiness(for: id, generation: "g1"), .refused)
    }

    func testEqualRevisionConflictBecomesIndeterminate() throws {
        var (ws, id) = try workspace(status: "refused", revision: 3)
        XCTAssertFalse(ws.refreshProposal(try snapshot("ready_for_approval", 3), for: id, generation: "g1", currentGeneration: "g1"))
        XCTAssertEqual(ws.session(id)?.promptProposal?.status, "refused")
        if case .indeterminate = ws.proposalReadiness(for: id, generation: "g1") {} else { XCTFail("conflict") }
        // Identical equal-revision reply is idempotent, not a conflict.
        var (ws2, id2) = try workspace(status: "ready_for_approval", revision: 3)
        XCTAssertTrue(ws2.refreshProposal(try snapshot("ready_for_approval", 3), for: id2, generation: "g1", currentGeneration: "g1"))
        XCTAssertEqual(ws2.proposalReadiness(for: id2, generation: "g1"), .ready)
    }

    func testReplyFromEarlierConnectionIsIgnored() throws {
        var (ws, id) = try workspace(status: "clarification_required", revision: 1)
        XCTAssertFalse(ws.refreshProposal(try snapshot("ready_for_approval", 2), for: id, generation: "g1", currentGeneration: "g2"))
        XCTAssertEqual(ws.session(id)?.promptProposal?.revision, 1)
    }

    func testMissingAndIndeterminateMarksAreNotActionableAndPersist() throws {
        var (ws, id) = try workspace(status: "ready_for_approval")
        ws.markProposalUnconfirmed(for: id, verdict: .missing, generation: "g1", detail: "STREAM_NOT_FOUND")
        XCTAssertEqual(ws.proposalReadiness(for: id, generation: "g1"), .missing("STREAM_NOT_FOUND"))
        ws.markProposalUnconfirmed(for: id, verdict: .indeterminate, generation: "g1", detail: "socket closed")
        XCTAssertEqual(ws.proposalReadiness(for: id, generation: "g1"), .indeterminate("socket closed"))
        let data = try JSONEncoder().encode(ws.sessions)
        let back = try JSONDecoder().decode([CAPTNativeSession].self, from: data)
        XCTAssertEqual(back.first?.proposalAuthority?.verdict, .indeterminate)
    }

    func testRefreshIsReadOnlyQueryOnly() throws {
        let runtime = PassMockRuntime()
        runtime.queries["get_state"] = ["ok": true, "result": CAPTPassControlsTests.stateDictionary(
            revision: 2, compilationStatus: "ready_for_approval", session: CAPTPassControlsTests.session(open: false))]
        let coordinator = CAPTChatCoordinator(client: runtime)
        _ = try coordinator.proposalState("pp-native-pass-1")
        XCTAssertEqual(runtime.log.map(\.op), ["get_state"])
        XCTAssertTrue(runtime.commands.isEmpty || runtime.log.allSatisfy { $0.op == "get_state" })
    }
}
