import XCTest
@testable import CAPTCoreDesktop

/// capt.passes/1 operator controls: model decoding, readiness, request
/// shaping and the coordinator's command/reload contract. The runtime side of
/// every rule is exercised for real in CAPTPassLiveRuntimeTests.
final class CAPTPassControlsTests: XCTestCase {
    static let question = "Should saved notes stay only on this computer, or also sync to your other devices?"

    static func session(
        phase: String = "intent", intent: Int = 0, forge: Int = 0, sigma: Int = 0,
        open: Bool = true, requested: Bool = true, enabled: Bool = false
    ) -> [String: Any] {
        [
            "protocol": "capt.passes/1", "phase": phase,
            "intent": ["passesCompleted": intent], "forge": ["passesCompleted": forge],
            "sigma": ["passesCompleted": sigma],
            "questions": [[
                "id": "UQ-1-1", "pass": 1, "findingId": "F-1-1", "question": question,
                "questionDigest": "sha256:q11", "status": open ? "open" : "answered",
            ]],
            "answers": open ? [] : [["questionId": "UQ-1-1", "answer": "Only this computer."]],
            "software": ["requested": requested, "enabled": enabled],
            "blockers": [], "defects": [],
        ]
    }

    static func proposal(
        revision: Int = 1, compilationStatus: String? = "clarification_required",
        status: String? = nil, session: [String: Any]? = CAPTPassControlsTests.session()
    ) throws -> CAPTPromptProposal {
        var value: [String: Any] = [
            "proposalId": "pp-native-pass-1", "revision": revision, "state": "active",
            "originalPrompt": "make my app remember stuff after i close it",
            "proposedPrompt": "compiled", "originalPromptDigest": "sha256:o",
            "proposedPromptDigest": "sha256:p", "stageChain": ["OMNI", "META", "FORGE", "SIGMA"],
            "stageRecords": [], "verificationContract": ["acceptanceCriteria": []],
            "unresolvedQuestions": [question], "targetRoot": "/repo", "rationale": "passes",
        ]
        if let compilationStatus { value["compilationStatus"] = compilationStatus }
        if let status { value["status"] = status }
        if let session { value["compilerSession"] = session }
        return try CAPTPromptProposal(dictionary: value)
    }

    // MARK: readiness never defaults to ready

    func testMissingOrReceiptStatusIsUnknownNotReady() throws {
        let missing = try Self.proposal(compilationStatus: nil, status: nil)
        XCTAssertEqual(missing.status, "unknown")
        XCTAssertFalse(missing.isReadyForApproval)
        XCTAssertFalse(missing.isUpgradeEligible)
        XCTAssertFalse(missing.isApprovalSelectable)
        for receipt in ["idempotent", "applied", "accepted", "ACCEPTED"] {
            let proposal = try Self.proposal(compilationStatus: nil, status: receipt)
            XCTAssertEqual(proposal.status, "unknown", receipt)
            XCTAssertFalse(proposal.isUpgradeEligible, receipt)
        }
    }

    func testCompilationStatusWinsOverReceiptStatus() throws {
        let proposal = try Self.proposal(compilationStatus: "refused", status: "ready_for_approval")
        XCTAssertEqual(proposal.status, "refused")
        XCTAssertFalse(proposal.isUpgradeEligible)
        XCTAssertFalse(proposal.isApprovalSelectable)
    }

    func testGovernedUpgradeOnlyWhenRuntimeSaysReady() throws {
        for status in ["clarification_required", "awaiting_software_toggle", "draft_generated",
                       "blocked", "refused", "compiler_unavailable", "unknown"] {
            let proposal = try Self.proposal(compilationStatus: status)
            XCTAssertTrue(proposal.isGoverned)
            XCTAssertFalse(proposal.isUpgradeEligible, status)
        }
        for status in ["blocked", "refused"] {
            XCTAssertFalse(try Self.proposal(compilationStatus: status).isApprovalSelectable, status)
        }
        let ready = try Self.proposal(
            compilationStatus: "ready_for_approval",
            session: Self.session(phase: "complete", intent: 3, forge: 3, sigma: 3, open: false, enabled: true)
        )
        XCTAssertTrue(ready.isUpgradeEligible)
    }

    func testLegacyClarificationBehaviourUnchangedWithoutPassSession() throws {
        var value: [String: Any] = [
            "proposalId": "pp-legacy", "revision": 0, "state": "active",
            "status": "clarification_required", "originalPrompt": "o", "proposedPrompt": "p",
            "originalPromptDigest": "sha256:o", "proposedPromptDigest": "sha256:p",
            "stageRecords": [["stage": "META", "executionEnabled": true]], "targetRoot": "/repo",
        ]
        let legacy = try CAPTPromptProposal(dictionary: value)
        XCTAssertFalse(legacy.isGoverned)
        XCTAssertTrue(legacy.isApprovalSelectable)
        XCTAssertTrue(legacy.isUpgradeEligible)
        value["stageRecords"] = []
        XCTAssertFalse(try CAPTPromptProposal(dictionary: value).isUpgradeEligible)
    }

    // MARK: session decoding and the software-development gate

    func testSessionDecodesStableQuestionIDsAndCounts() throws {
        let proposal = try Self.proposal()
        let pass = try XCTUnwrap(proposal.passSession)
        XCTAssertEqual(pass.protocolVersion, "capt.passes/1")
        XCTAssertEqual(pass.openQuestions.map(\.id), ["UQ-1-1"])
        XCTAssertEqual(pass.openQuestions.first?.question, Self.question)
        XCTAssertEqual(pass.openQuestions.first?.questionDigest, "sha256:q11")
        XCTAssertEqual([pass.intentPasses, pass.forgePasses, pass.sigmaPasses], [0, 0, 0])
        XCTAssertFalse(pass.canResume, "open questions must be answered, not resumed past")
    }

    func testSoftwareToggleDisabledUntilIntentPassThree() throws {
        XCTAssertEqual(
            CAPTPassSession(dictionary: Self.session())?.softwareToggle,
            .disabled(reason: "Answer the open questions first (intent pass 0 of 3).")
        )
        for done in 0..<3 {
            let pass = CAPTPassSession(dictionary: Self.session(intent: done, open: false))
            XCTAssertEqual(pass?.softwareToggle,
                           .disabled(reason: "Available after intent pass 3 of 3 (now \(done) of 3)."))
            XCTAssertFalse(pass?.softwareToggle.isAvailable ?? true)
        }
        // Three passes counted but phase not complete is still disabled.
        XCTAssertFalse(CAPTPassSession(dictionary: Self.session(phase: "intent", intent: 3, open: false))?
            .softwareToggle.isAvailable ?? true)
        let ready = CAPTPassSession(dictionary: Self.session(phase: "intent_complete", intent: 3, open: false))
        XCTAssertEqual(ready?.softwareToggle,
                       .available(reason: "Intent passes complete. Enabling runs FORGE and SIGMA (3 passes each)."))
        XCTAssertEqual(CAPTPassSession(dictionary: Self.session(phase: "engineering", intent: 3,
                                                                open: false, enabled: true))?.softwareToggle,
                       .enabled)
    }

    func testNormalProposalNeverOffersTheEngineeringTransition() throws {
        // Captain decision 2026-12-11: only software-development proposals engineer.
        for (phase, intent, open) in [("intent", 0, true), ("intent", 2, false), ("intent_complete", 3, false)] {
            let pass = try XCTUnwrap(CAPTPassSession(dictionary: Self.session(
                phase: phase, intent: intent, open: open, requested: false)))
            XCTAssertEqual(pass.softwareToggle, .notOffered(reason: CAPTPassSession.normalModeReason))
            XCTAssertFalse(pass.softwareToggle.isOffered)
            XCTAssertFalse(pass.softwareToggle.isAvailable)
        }
        XCTAssertTrue(CAPTPassSession(dictionary: Self.session())?.softwareToggle.isOffered ?? false)
    }

    func testPassSessionSurvivesEncryptedSessionCacheRoundTrip() throws {
        let proposal = try Self.proposal()
        let data = try JSONEncoder().encode(proposal)
        let decoded = try JSONDecoder().decode(CAPTPromptProposal.self, from: data)
        XCTAssertEqual(decoded, proposal)
        XCTAssertEqual(decoded.passSession?.openQuestions.map(\.id), ["UQ-1-1"])
    }

    func testCacheWrittenBeforePassSessionStillDecodes() throws {
        let legacy = try Self.proposal(session: nil)
        var json = try XCTUnwrap(
            JSONSerialization.jsonObject(with: JSONEncoder().encode(legacy)) as? [String: Any]
        )
        json.removeValue(forKey: "passSession")
        json.removeValue(forKey: "blockingQuestions")
        json.removeValue(forKey: "artifactStatus")
        let decoded = try JSONDecoder().decode(
            CAPTPromptProposal.self, from: JSONSerialization.data(withJSONObject: json)
        )
        XCTAssertNil(decoded.passSession)
        XCTAssertEqual(decoded.status, "clarification_required")
    }

    // MARK: answer shaping

    func testAnswerPayloadKeepsExactCaseAndBindsDigestOnlyToExactID() throws {
        let proposal = try Self.proposal(revision: 4)
        let payload = CAPTPassControls.answerPayload(
            proposal, answers: ["UQ-1-1": "  Only this computer.  ", "uq-1-1": "wrong case"]
        )
        XCTAssertEqual(payload["proposalId"] as? String, "pp-native-pass-1")
        XCTAssertEqual(payload["proposalRevision"] as? Int, 4)
        let answers = try XCTUnwrap(payload["answers"] as? [[String: Any]])
        XCTAssertEqual(answers.map { $0["questionId"] as? String }, ["UQ-1-1", "uq-1-1"])
        XCTAssertEqual(answers[0]["answer"] as? String, "Only this computer.")
        XCTAssertEqual(answers[0]["questionDigest"] as? String, "sha256:q11")
        XCTAssertNil(answers[1]["questionDigest"], "a case-changed id is not the same question")
    }

    func testSubmitEnabledOnlyWhenEveryOpenQuestionHasText() throws {
        let proposal = try Self.proposal()
        XCTAssertFalse(CAPTPassControls.allOpenQuestionsAnswered(proposal, answers: [:]))
        XCTAssertFalse(CAPTPassControls.allOpenQuestionsAnswered(proposal, answers: ["UQ-1-1": "   "]))
        XCTAssertFalse(CAPTPassControls.allOpenQuestionsAnswered(proposal, answers: ["uq-1-1": "x"]))
        XCTAssertTrue(CAPTPassControls.allOpenQuestionsAnswered(proposal, answers: ["UQ-1-1": "x"]))
    }

    // MARK: coordinator command and reload contract (mock transport)

    func testAnswerSendsAuthoritativeCommandThenReloadsPersistedState() throws {
        let client = PassMockRuntime()
        let after = Self.stateDictionary(revision: 2, compilationStatus: "awaiting_software_toggle",
                                         session: Self.session(phase: "intent_complete", intent: 3, open: false))
        client.queries["get_state"] = ["ok": true, "result": after]
        // The command receipt claims nothing about readiness; the reload decides.
        client.commands["answer_prompt_proposal_questions"] = ["status": "accepted", "result": ["status": "idempotent"]]
        let coordinator = CAPTChatCoordinator(client: client)
        let updated = try coordinator.answerQuestions(try Self.proposal(revision: 1), answers: ["UQ-1-1": "Only this computer."])

        XCTAssertEqual(client.log.map(\.op), ["answer_prompt_proposal_questions", "get_state"])
        XCTAssertEqual(client.log[0].key, "native-answer-pp-native-pass-1-r1")
        XCTAssertEqual(client.log[0].payload["proposalRevision"] as? Int, 1)
        XCTAssertEqual(client.log[0].payload["resume"] as? Bool, true)
        XCTAssertEqual(client.log[1].payload["streamId"] as? String, "prompt_proposal-pp-native-pass-1")
        XCTAssertEqual(updated.revision, 2)
        XCTAssertEqual(updated.status, "awaiting_software_toggle")
        XCTAssertFalse(updated.isUpgradeEligible)
        XCTAssertTrue(updated.passSession?.softwareToggle.isAvailable ?? false)
    }

    func testRuntimeRejectionIsThrownWithCodeAndNotReloadedAsSuccess() throws {
        let client = PassMockRuntime()
        client.commands["enable_prompt_proposal_software_development"] = [
            "status": "rejected",
            "error": ["code": "PROMPT_PROPOSAL_SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3", "message": "intent pass 0 of 3"],
        ]
        let coordinator = CAPTChatCoordinator(client: client)
        XCTAssertThrowsError(try coordinator.enableSoftwareDevelopment(try Self.proposal())) { error in
            XCTAssertTrue(String(describing: error).contains("SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3"), "\(error)")
        }
        XCTAssertEqual(client.log.map(\.op), ["enable_prompt_proposal_software_development"])
        XCTAssertEqual(client.log[0].key, "native-software-pp-native-pass-1-r1")
    }

    func testResumeCarriesRevisionAndExplicitIndeterminateAcknowledgement() throws {
        let client = PassMockRuntime()
        client.queries["get_state"] = ["ok": true, "result": Self.stateDictionary(revision: 3, compilationStatus: "blocked",
                                                                                   session: Self.session(phase: "engineering", intent: 3, forge: 1, open: false, enabled: true))]
        client.commands["resume_prompt_proposal_compilation"] = ["status": "accepted", "result": [:]]
        let coordinator = CAPTChatCoordinator(client: client)
        let updated = try coordinator.resumeCompilation(try Self.proposal(revision: 2), acknowledgeIndeterminate: true)
        XCTAssertEqual(client.log[0].payload["acknowledgeIndeterminate"] as? Bool, true)
        XCTAssertEqual(client.log[0].payload["proposalRevision"] as? Int, 2)
        XCTAssertEqual(updated.status, "blocked")
        XCTAssertFalse(updated.isUpgradeEligible)
        XCTAssertFalse(updated.isApprovalSelectable)
    }

    func testUnknownStreamOnReloadFailsClosed() throws {
        let client = PassMockRuntime()
        client.queries["get_state"] = ["ok": false, "error": "unknown stream prompt_proposal-pp-native-pass-1"]
        XCTAssertThrowsError(try CAPTChatCoordinator(client: client).proposalState("pp-native-pass-1"))
    }

    // MARK: workspace adoption (restore / reconnect / command result)

    func testWorkspaceAdoptsOnlyNewerSnapshotOfTheSameProposal() throws {
        var workspace = CAPTNativeChatWorkspace()
        _ = workspace.newChat(id: UUID(), provider: "scripted", model: "m", targetRoot: "/repo")
        let id = try XCTUnwrap(workspace.beginPrompt(
            "make my app remember stuff after i close it", provider: "scripted", model: "m", targetRoot: "/repo"
        ))
        let original = try Self.proposal(revision: 1)
        workspace.receiveProposal(original, for: id)

        var other = Self.stateDictionary(revision: 9, compilationStatus: "ready_for_approval", session: Self.session())
        other["proposalId"] = "pp-native-other"
        XCTAssertFalse(workspace.refreshProposal(try CAPTPromptProposal(dictionary: other), for: id))
        XCTAssertFalse(workspace.refreshProposal(try Self.proposal(revision: 0), for: id))
        XCTAssertEqual(workspace.session(id)?.promptProposal, original)

        let newer = try Self.proposal(revision: 2, compilationStatus: "awaiting_software_toggle",
                                      session: Self.session(phase: "intent_complete", intent: 3, open: false))
        XCTAssertTrue(workspace.refreshProposal(newer, for: id))
        XCTAssertEqual(workspace.session(id)?.promptProposal, newer)
        XCTAssertEqual(workspace.flow(for: id).phase, .reviewingProposal)
        XCTAssertEqual(workspace.session(id)?.messages.last?.text,
                       "Runtime compilation status: awaiting_software_toggle (intent 3/3, FORGE 0/3, SIGMA 0/3). Not ready for approval.")
    }

    static func stateDictionary(revision: Int, compilationStatus: String, session: [String: Any]) -> [String: Any] {
        [
            "proposalId": "pp-native-pass-1", "revision": revision, "state": "active",
            "compilationStatus": compilationStatus,
            "originalPrompt": "make my app remember stuff after i close it",
            "proposedPrompt": "compiled", "originalPromptDigest": "sha256:o",
            "proposedPromptDigest": "sha256:p", "stageChain": ["OMNI", "META", "FORGE", "SIGMA"],
            "stageRecords": [], "verificationContract": ["acceptanceCriteria": []],
            "unresolvedQuestions": [], "targetRoot": "/repo", "rationale": "passes",
            "provider": "scripted", "model": "m",
            "compilerSession": session,
        ]
    }
}

final class PassMockRuntime: CAPTRuntimeCommanding {
    struct Call { let op: String; let payload: [String: Any]; let key: String? }
    var log: [Call] = []
    var commands: [String: [String: Any]] = [:]
    var queries: [String: [String: Any]] = [:]

    func connect() throws -> [String: Any] { [:] }
    func disconnect() {}
    func query(op: String, payload: [String: Any]) throws -> [String: Any] {
        log.append(Call(op: op, payload: payload, key: nil))
        return queries[op] ?? ["ok": false, "error": "no mock for " + op]
    }
    func command(op: String, payload: [String: Any], idempotencyKey: String?) throws -> [String: Any] {
        log.append(Call(op: op, payload: payload, key: idempotencyKey))
        return commands[op] ?? ["status": "rejected", "error": "no mock for " + op]
    }
}
