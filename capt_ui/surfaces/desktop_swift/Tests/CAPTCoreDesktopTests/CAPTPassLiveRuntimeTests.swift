import XCTest
@testable import CAPTCoreDesktop

/// capt.passes/1 native client against a REAL CAPT runtime daemon.
///
/// Driven by tests/capt_runtime/swift_pass_probe.py, which starts an isolated
/// daemon (scripted loopback compiler, no model, no network), runs these
/// phases in order and restarts the daemon between phases 1 and 2. Every phase
/// is skipped unless CAPT_PASS_PROBE_PHASE selects it, so a normal `swift test`
/// never touches a runtime.
///
/// Real here: CAPTRuntimeClient (Unix socket + token), CAPTChatCoordinator,
/// CAPTPromptProposal/CAPTPassSession decoding, CAPTNativeChatWorkspace and
/// the encrypted native session cache, RuntimeService/EventStore, restart.
/// Not exercised: SwiftUI views and CAPTOperatorStore (macOS app target).
private struct PassProbeSessionKey: CAPTSessionKeyProviding {
    let bytes: Data
    func keyData() throws -> Data { bytes }
}

final class CAPTPassLiveRuntimeTests: XCTestCase {
    private struct Probe {
        let socket: String
        let token: String
        let target: String
        let provider: String
        let model: String
        let stateFile: URL
        let cacheFile: URL
    }

    private static let question =
        "Should saved notes stay only on this computer, or also sync to your other devices?"
    private static let cacheKey = PassProbeSessionKey(bytes: Data(repeating: 0x5a, count: 32))

    private func probe(phase: String) throws -> Probe {
        let env = ProcessInfo.processInfo.environment
        guard env["CAPT_PASS_PROBE_PHASE"] == phase,
              let socket = env["CAPT_PASS_PROBE_SOCKET"], let token = env["CAPT_PASS_PROBE_TOKEN"],
              let target = env["CAPT_PASS_PROBE_TARGET"], let state = env["CAPT_PASS_PROBE_STATE"] else {
            throw XCTSkip("Run via tests/capt_runtime/swift_pass_probe.py (phase \(phase))")
        }
        let stateFile = URL(fileURLWithPath: state)
        return Probe(
            socket: socket, token: token, target: target,
            provider: env["CAPT_PASS_PROBE_PROVIDER"] ?? "scripted",
            model: env["CAPT_PASS_PROBE_MODEL"] ?? "scripted-pass-fixture",
            stateFile: stateFile,
            cacheFile: stateFile.deletingLastPathComponent().appendingPathComponent("native_sessions.enc")
        )
    }

    private func connect(_ probe: Probe) throws -> (CAPTRuntimeClient, CAPTChatCoordinator) {
        let client = CAPTRuntimeClient(socketPath: probe.socket, tokenPath: probe.token)
        _ = try client.connect()
        return (client, CAPTChatCoordinator(client: client))
    }

    private func expectRejection(_ code: String, _ body: () throws -> Void, line: UInt = #line) {
        XCTAssertThrowsError(try body(), line: line) { error in
            XCTAssertTrue(String(describing: error).contains(code), "expected \(code), got \(error)", line: line)
        }
    }

    private func record(_ probe: Probe, _ values: [String: Any]) throws {
        var current = (try? JSONSerialization.jsonObject(with: Data(contentsOf: probe.stateFile))) as? [String: Any] ?? [:]
        values.forEach { current[$0.key] = $0.value }
        try JSONSerialization.data(withJSONObject: current, options: [.sortedKeys, .prettyPrinted])
            .write(to: probe.stateFile)
    }

    private func recorded(_ probe: Probe) throws -> [String: Any] {
        try XCTUnwrap(JSONSerialization.jsonObject(with: Data(contentsOf: probe.stateFile)) as? [String: Any])
    }

    /// Phase 1: compile, show the question, refuse early toggle and wrong ID,
    /// then persist the native session cache exactly as the app does.
    func testPhase1CompileQuestionEarlyToggleAndWrongID() throws {
        let probe = try probe(phase: "1")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }

        var workspace = CAPTNativeChatWorkspace()
        _ = workspace.newChat(id: UUID(), provider: probe.provider, model: probe.model, targetRoot: probe.target)
        let sessionID = try XCTUnwrap(workspace.beginPrompt(
            "make my app remember stuff after i close it",
            provider: probe.provider, model: probe.model, targetRoot: probe.target
        ))
        let compiled = try coordinator.compileProposal(
            original: "make my app remember stuff after i close it", targetRoot: probe.target,
            provider: probe.provider, model: probe.model, developmentMode: true
        )
        // The app adopts the authoritative snapshot, not the command receipt.
        let proposal = try coordinator.proposalState(compiled.proposalID)
        workspace.receiveProposal(proposal, for: sessionID)

        XCTAssertEqual(proposal.status, "clarification_required")
        XCTAssertFalse(proposal.isReadyForApproval)
        XCTAssertFalse(proposal.isUpgradeEligible, "no fake readiness before the passes complete")
        let pass = try XCTUnwrap(proposal.passSession)
        XCTAssertEqual(pass.openQuestions.map(\.id), ["UQ-1-1"])
        XCTAssertEqual(pass.openQuestions.first?.question, Self.question)
        XCTAssertEqual(pass.intentPasses, 0)
        XCTAssertEqual(pass.softwareToggle, .disabled(reason: "Answer the open questions first (intent pass 0 of 3)."))

        // Early toggle: the runtime refuses even if a client sends it anyway.
        expectRejection("SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3") {
            _ = try coordinator.enableSoftwareDevelopment(proposal)
        }
        // Wrong (case-changed) ID: refused, nothing recorded.
        expectRejection("ANSWER_UNKNOWN_QUESTION") {
            _ = try coordinator.answerQuestions(proposal, answers: ["uq-1-1": "Only this computer."])
        }
        let unchanged = try coordinator.proposalState(proposal.proposalID)
        XCTAssertEqual(unchanged.revision, proposal.revision)
        XCTAssertEqual(unchanged.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
        XCTAssertEqual(unchanged.passSession?.answeredQuestionIDs, [])

        let store = CAPTEncryptedSessionStore(fileURL: probe.cacheFile, keyProvider: Self.cacheKey)
        try store.save(workspace.sessions)
        try record(probe, ["proposalId": proposal.proposalID, "revision": proposal.revision,
                           "sessionId": sessionID.uuidString])
    }

    /// Phase 2 (after a daemon restart, fresh client): restore the pending
    /// question from the native cache + runtime, read-only. The driver checks
    /// that no compiler call happened during this phase.
    func testPhase2RestoreAfterRestartIsReadOnly() throws {
        let probe = try probe(phase: "2")
        let state = try recorded(probe)
        let proposalID = try XCTUnwrap(state["proposalId"] as? String)
        let sessionID = try XCTUnwrap(UUID(uuidString: try XCTUnwrap(state["sessionId"] as? String)))
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }

        let store = CAPTEncryptedSessionStore(fileURL: probe.cacheFile, keyProvider: Self.cacheKey)
        var workspace = CAPTNativeChatWorkspace()
        workspace.mergeRestoredSessions(try store.load())
        let cached = try XCTUnwrap(workspace.session(sessionID)?.promptProposal)
        XCTAssertEqual(cached.proposalID, proposalID)

        let snapshot = try coordinator.proposalState(proposalID)
        XCTAssertEqual(snapshot.revision, state["revision"] as? Int)
        // Same revision and status: adopted without a transcript change.
        XCTAssertTrue(workspace.refreshProposal(snapshot, for: sessionID))
        let restored = try XCTUnwrap(workspace.session(sessionID)?.promptProposal)
        XCTAssertEqual(restored.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
        XCTAssertEqual(restored.passSession?.openQuestions.first?.question, Self.question)
        XCTAssertEqual(restored.status, "clarification_required")
        XCTAssertEqual(workspace.flow(for: sessionID).phase, .reviewingProposal)
        XCTAssertFalse(restored.isUpgradeEligible)
    }

    /// Phase 3: answer through the authoritative command, stale revision,
    /// explicit toggle, ready; then a refusal that is never shown ready.
    func testPhase3AnswerStaleRevisionToggleReadyAndRefusal() throws {
        let probe = try probe(phase: "3")
        let state = try recorded(probe)
        let proposalID = try XCTUnwrap(state["proposalId"] as? String)
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }

        let pending = try coordinator.proposalState(proposalID)
        let answered = try coordinator.answerQuestions(pending, answers: ["UQ-1-1": "Only this computer."])
        XCTAssertEqual(answered.status, "awaiting_software_toggle")
        XCTAssertGreaterThan(answered.revision, pending.revision)
        let pass = try XCTUnwrap(answered.passSession)
        XCTAssertEqual(pass.intentPasses, 3)
        XCTAssertEqual(pass.answeredQuestionIDs, ["UQ-1-1"])
        XCTAssertTrue(pass.openQuestions.isEmpty)
        XCTAssertTrue(pass.softwareToggle.isAvailable)
        XCTAssertFalse(answered.isUpgradeEligible, "intent complete is not engineering-ready")

        // Stale revision: the pre-answer snapshot can no longer drive anything.
        expectRejection("REVISION_MISMATCH") { _ = try coordinator.enableSoftwareDevelopment(pending) }

        let ready = try coordinator.enableSoftwareDevelopment(answered)
        XCTAssertEqual(ready.status, "ready_for_approval")
        XCTAssertTrue(ready.isUpgradeEligible)
        XCTAssertEqual(ready.passSession?.forgePasses, 3)
        XCTAssertEqual(ready.passSession?.sigmaPasses, 3)
        XCTAssertEqual(ready.artifactStatus, "valid")
        expectRejection("SOFTWARE_ALREADY_ENABLED") { _ = try coordinator.enableSoftwareDevelopment(ready) }

        // Refusal: a template-only SDR is refused and never offered as ready.
        let template = try coordinator.proposalState(try coordinator.compileProposal(
            original: "Implement the app and write a deployment template report", targetRoot: probe.target,
            provider: probe.provider, model: probe.model, developmentMode: true
        ).proposalID)
        XCTAssertEqual(template.status, "awaiting_software_toggle")
        let refused = try coordinator.enableSoftwareDevelopment(template)
        XCTAssertEqual(refused.status, "refused")
        XCTAssertEqual(refused.artifactStatus, "invalid")
        XCTAssertFalse(refused.isUpgradeEligible)
        XCTAssertFalse(refused.isApprovalSelectable)
        expectRejection("NOT_ELIGIBLE_FOR_UPGRADE") {
            _ = try coordinator.requestApproval(proposal: refused, selection: .upgrade)
        }
        try record(probe, ["readyProposalId": ready.proposalID, "refusedProposalId": refused.proposalID])
    }

    /// Phase 4: a normal-mode proposal completes intent and is never offered,
    /// nor granted, the engineering phase. The driver checks that this phase
    /// made zero FORGE/SIGMA calls.
    func testPhase4NormalProposalCannotPivotToEngineering() throws {
        let probe = try probe(phase: "4")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }

        let normal = try coordinator.proposalState(try coordinator.compileProposal(
            original: "write a short guide for my staff on opening the shop", targetRoot: probe.target,
            provider: probe.provider, model: probe.model, developmentMode: false
        ).proposalID)
        XCTAssertEqual(normal.status, "ready_for_approval")
        let pass = try XCTUnwrap(normal.passSession)
        XCTAssertFalse(pass.softwareRequested)
        XCTAssertEqual(pass.intentPasses, 3)
        XCTAssertEqual(pass.softwareToggle, .notOffered(reason: CAPTPassSession.normalModeReason))

        expectRejection("SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE") {
            _ = try coordinator.enableSoftwareDevelopment(normal)
        }
        let after = try coordinator.proposalState(normal.proposalID)
        XCTAssertEqual(after, normal, "a refused pivot records nothing")
        try record(probe, ["normalProposalId": normal.proposalID])
    }

    /// Phase 5: a software-development compile whose target root is an alias
    /// (symlink) is refused by the runtime before any compiler call, and the
    /// client surfaces it as a typed runtime refusal, not a malformed response.
    /// The driver checks that this phase made zero compiler calls.
    func testPhase5AliasTargetRootIsRefusedBeforeCompilerAsRuntimeRefusal() throws {
        let probe = try probe(phase: "5")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }

        let target = URL(fileURLWithPath: probe.target)
        let alias = target.deletingLastPathComponent().appendingPathComponent("alias-target")
        try? FileManager.default.removeItem(at: alias)
        try FileManager.default.createSymbolicLink(at: alias, withDestinationURL: target)
        defer { try? FileManager.default.removeItem(at: alias) }

        XCTAssertThrowsError(try coordinator.compileProposal(
            original: "make my app remember stuff after i close it", targetRoot: alias.path,
            provider: probe.provider, model: probe.model, developmentMode: true
        )) { error in
            guard case CAPTRuntimeClientError.runtimeRejected(let message) = error else {
                return XCTFail("expected runtimeRejected, got \(error)")
            }
            XCTAssertTrue(message.contains("PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL"), message)
            XCTAssertTrue(error.localizedDescription.hasPrefix("CAPT runtime refused: "), error.localizedDescription)
            XCTAssertFalse(error.localizedDescription.contains("Malformed"), error.localizedDescription)
        }
        try record(probe, ["aliasRefused": true])
    }

    // MARK: council P0-3 native approval witness (phases 6-10)
    //
    // The driver puts an INDEPENDENT recorder process between the daemon and
    // the scripted provider and checks, per phase, how many execution requests
    // actually arrived (positive exactly once; every negative zero), then runs
    // exec_witness_verify.py on the recorder's own bytes.

    private static let fakeDefaultA = CAPTNewChatDefaults(
        providerID: "ollama", modelID: "default-model-a", targetRoot: "/nonexistent-default-a/CAPT_core")
    private static let changedDefaultC = CAPTNewChatDefaults(
        providerID: "other", modelID: "default-model-c", targetRoot: "/nonexistent-default-c/elsewhere")

    private func pending(_ p: CAPTPendingApproval, objective: String) -> CAPTPendingApproval {
        CAPTPendingApproval(requestID: p.requestID, missionID: p.missionID, taskID: p.taskID,
                            driverRunID: p.driverRunID, objective: objective, targetRoot: p.targetRoot,
                            provider: p.provider, model: p.model, reasoningEffort: p.reasoningEffort,
                            promptAssemblyDigest: p.promptAssemblyDigest, skillNames: p.skillNames,
                            expiresAt: p.expiresAt, proposalID: p.proposalID,
                            proposalRevision: p.proposalRevision, selectedPromptKind: p.selectedPromptKind)
    }

    /// Phase 6: the operator selects B (the probe target) while the default is
    /// A; the first send binds B, the compile stops at UQ-1-1, and the app
    /// cache is saved. The driver then restarts the daemon (interruption).
    func testPhase6SelectionBBindsAndClarificationIsInterrupted() throws {
        let probe = try probe(phase: "6")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }
        let selection = try CAPTFirstSendSelectionResolver.resolve(
            visibleProvider: probe.provider, visibleModel: probe.model, visibleTargetRoot: probe.target,
            defaults: Self.fakeDefaultA).get()
        XCTAssertFalse(selection.targetRootIsDefault)
        var workspace = CAPTNativeChatWorkspace()
        _ = workspace.newChat(provider: selection.providerID, model: selection.modelID, targetRoot: selection.targetRoot)
        let sessionID = try XCTUnwrap(workspace.beginPrompt(
            "make my app remember stuff after i close it", provider: selection.providerID,
            model: selection.modelID, targetRoot: selection.targetRoot))
        let compiled = try coordinator.compileProposal(
            original: "make my app remember stuff after i close it", targetRoot: selection.targetRoot,
            provider: selection.providerID, model: selection.modelID, developmentMode: true)
        let proposal = try coordinator.proposalState(compiled.proposalID)
        workspace.receiveProposal(proposal, for: sessionID, generation: "gen-6")
        XCTAssertEqual(proposal.targetRoot, probe.target)
        XCTAssertEqual(proposal.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
        let cache = probe.cacheFile.deletingLastPathComponent().appendingPathComponent("witness_sessions.enc")
        try CAPTEncryptedSessionStore(fileURL: cache, keyProvider: Self.cacheKey).save(workspace.sessions)
        try record(probe, ["witnessProposalId": proposal.proposalID, "witnessSessionId": sessionID.uuidString,
                           "witnessRevisionAtInterrupt": proposal.revision])
    }

    /// Phase 7 (after restart, default changed to C): B and UQ-1-1 are
    /// restored from the cache; the read-only refresh adopts nothing new and
    /// the cached state is not ready. Driver: zero compiler calls, zero
    /// recorder entries in this phase.
    func testPhase7RestartWithChangedDefaultRestoresBAndQuestionReadOnly() throws {
        let probe = try probe(phase: "7")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }
        let state = try recorded(probe)
        let sessionID = try XCTUnwrap(UUID(uuidString: try XCTUnwrap(state["witnessSessionId"] as? String)))
        let cache = probe.cacheFile.deletingLastPathComponent().appendingPathComponent("witness_sessions.enc")
        var workspace = CAPTNativeChatWorkspace(
            sessions: try CAPTEncryptedSessionStore(fileURL: cache, keyProvider: Self.cacheKey).load(),
            activeSessionID: sessionID)
        let session = try XCTUnwrap(workspace.session(sessionID))
        XCTAssertEqual([session.provider, session.model, session.targetRoot], [probe.provider, probe.model, probe.target])
        XCTAssertNotEqual(session.targetRoot, Self.changedDefaultC.targetRoot)
        XCTAssertEqual(session.promptProposal?.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
        let snapshot = try coordinator.proposalState(try XCTUnwrap(state["witnessProposalId"] as? String))
        XCTAssertEqual(snapshot.revision, state["witnessRevisionAtInterrupt"] as? Int)
        XCTAssertTrue(workspace.refreshProposal(snapshot, for: sessionID, generation: "gen-7", currentGeneration: "gen-7"))
        XCTAssertEqual(workspace.proposalReadiness(for: sessionID, generation: "gen-7"),
                       .awaitingOperator("clarification_required"))
        try CAPTEncryptedSessionStore(fileURL: cache, keyProvider: Self.cacheKey).save(workspace.sessions)
    }

    /// Phase 8: answer, explicit toggle after pass 3, Ready confirmed on this
    /// connection. A stale Ready from an earlier connection is ignored. A
    /// mismatched objective on a separate negative branch is refused (zero
    /// executions), then the unchanged valid branch runs exactly once.
    func testPhase8NegativeBranchRefusedThenValidBranchRunsOnce() throws {
        let probe = try probe(phase: "8")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }
        let state = try recorded(probe)
        let sessionID = try XCTUnwrap(UUID(uuidString: try XCTUnwrap(state["witnessSessionId"] as? String)))
        let cache = probe.cacheFile.deletingLastPathComponent().appendingPathComponent("witness_sessions.enc")
        var workspace = CAPTNativeChatWorkspace(
            sessions: try CAPTEncryptedSessionStore(fileURL: cache, keyProvider: Self.cacheKey).load(),
            activeSessionID: sessionID)
        var proposal = try XCTUnwrap(workspace.session(sessionID)?.promptProposal)
        proposal = try coordinator.answerQuestions(proposal, answers: ["UQ-1-1": "Only this computer."])
        XCTAssertTrue(workspace.refreshProposal(proposal, for: sessionID, generation: "gen-8", currentGeneration: "gen-8"))
        XCTAssertEqual(proposal.status, "awaiting_software_toggle")
        proposal = try coordinator.enableSoftwareDevelopment(proposal)
        XCTAssertEqual(proposal.status, "ready_for_approval")
        // A delayed reply from the earlier connection cannot confirm or reopen anything.
        XCTAssertFalse(workspace.refreshProposal(proposal, for: sessionID, generation: "gen-7", currentGeneration: "gen-8"))
        XCTAssertFalse(workspace.proposalReadiness(for: sessionID, generation: "gen-8").isActionable)
        XCTAssertTrue(workspace.refreshProposal(proposal, for: sessionID, generation: "gen-8", currentGeneration: "gen-8"))
        XCTAssertEqual(workspace.proposalReadiness(for: sessionID, generation: "gen-8"), .ready)
        let digest = try XCTUnwrap(proposal.proposedPrompt.range(of: "SDR digest: sha256:"))
        let sdrDigest = String(proposal.proposedPrompt[digest.upperBound...].prefix(64))

        // Negative branch: approval A1, then a substituted SDR digest in the objective.
        let a1 = try coordinator.requestApproval(proposal: proposal, selection: .upgrade)
        let substituted = proposal.proposedPrompt.replacingOccurrences(of: sdrDigest, with: String(repeating: "0", count: 64))
        expectRejection("AT_EXECUTION") { _ = try coordinator.approveAndRun(pending(a1, objective: substituted)) }
        try record(probe, ["negativeApprovalId": a1.requestID])

        // Valid branch: approval A2 with the unchanged prompt reaches the executor once.
        let a2 = try coordinator.requestApproval(proposal: proposal, selection: .upgrade)
        XCTAssertEqual(a2.objective, proposal.proposedPrompt)
        let result = try coordinator.approveAndRun(a2)
        XCTAssertTrue(result.text.contains("CAPT_EXEC_RECEIVED"), result.text)
        try record(probe, ["positiveApprovalId": a2.requestID, "positiveObjective": a2.objective,
                           "positiveProposalId": proposal.proposalID])
    }

    /// Phase 9: Normal intent-only control. Driver: one more execution, zero
    /// FORGE/SIGMA calls.
    func testPhase9NormalIntentOnlyControlRunsOnceWithoutEngineering() throws {
        let probe = try probe(phase: "9")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }
        let normal = try coordinator.proposalState(try coordinator.compileProposal(
            original: "write a short guide for my staff on opening the shop", targetRoot: probe.target,
            provider: probe.provider, model: probe.model, developmentMode: false).proposalID)
        XCTAssertEqual(normal.status, "ready_for_approval")
        XCTAssertFalse(normal.proposedPrompt.contains("=== CAPT SDR HANDOFF"))
        let approval = try coordinator.requestApproval(proposal: normal, selection: .upgrade)
        _ = try coordinator.approveAndRun(approval)
        try record(probe, ["normalApprovalId": approval.requestID, "normalObjective": approval.objective,
                           "normalWitnessProposalId": normal.proposalID])
    }

    /// Phase 10: changed target and changed revision after native approval
    /// are refused at execution. Driver: zero executions in this phase.
    func testPhase10RetargetAndRevisionChangeRecordZero() throws {
        let probe = try probe(phase: "10")
        let (client, coordinator) = try connect(probe)
        defer { client.disconnect() }
        let fm = FileManager.default
        let base = URL(fileURLWithPath: probe.target).deletingLastPathComponent()
        let targetB = base.appendingPathComponent("target-b")
        try? fm.removeItem(at: targetB)
        try fm.createDirectory(at: targetB, withIntermediateDirectories: false)
        try "NOTES = []\n".write(to: targetB.appendingPathComponent("notes.py"), atomically: true, encoding: .utf8)

        func ready(_ root: String) throws -> CAPTPromptProposal {
            var p = try coordinator.proposalState(try coordinator.compileProposal(
                original: "make my app remember stuff after i close it", targetRoot: root,
                provider: probe.provider, model: probe.model, developmentMode: true).proposalID)
            p = try coordinator.answerQuestions(p, answers: ["UQ-1-1": "Only this computer."])
            return try coordinator.enableSoftwareDevelopment(p)
        }
        // Retarget: a different directory now sits at the approved path.
        let pB = try ready(targetB.path)
        let aB = try coordinator.requestApproval(proposal: pB, selection: .upgrade)
        try fm.moveItem(at: targetB, to: base.appendingPathComponent("target-b-old"))
        try fm.createDirectory(at: targetB, withIntermediateDirectories: false)
        expectRejection("PROMPT_PROPOSAL_TARGET_CHANGED_AT_EXECUTION") { _ = try coordinator.approveAndRun(aB) }

        // Revision changed after approval.
        let pR = try ready(probe.target)
        let aR = try coordinator.requestApproval(proposal: pR, selection: .upgrade)
        let revised = try client.command(op: "revise_prompt_proposal",
                                         payload: ["proposalId": pR.proposalID, "proposedPrompt": pR.proposedPrompt],
                                         idempotencyKey: "probe-revise-" + UUID().uuidString)
        XCTAssertNotEqual(revised["status"] as? String, "rejected", "\(revised)")
        expectRejection("PROMPT_PROPOSAL_REVISION_MISMATCH_AT_EXECUTION") { _ = try coordinator.approveAndRun(aR) }
        try record(probe, ["retargetRefused": true, "revisionRefused": true])
    }
}
