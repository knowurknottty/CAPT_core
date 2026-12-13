import Foundation
import CAPTCoreDesktop

actor CAPTBackgroundRuntime {
    private let client: CAPTRuntimeClient
    private let coordinator: CAPTChatCoordinator
    private let bootstrapper: CAPTRuntimeBootstrapper
    private let operatorCLI: CAPTOperatorCLI

    init(
        client: CAPTRuntimeClient = CAPTRuntimeClient(),
        bootstrapper: CAPTRuntimeBootstrapper = CAPTRuntimeBootstrapper(),
        operatorCLI: CAPTOperatorCLI = CAPTOperatorCLI()
    ) {
        self.client = client
        self.coordinator = CAPTChatCoordinator(client: client)
        self.bootstrapper = bootstrapper
        self.operatorCLI = operatorCLI
    }

    init(profile: CAPTRuntimeProfile) {
        let client = CAPTRuntimeClient(profile: profile)
        self.client = client
        self.coordinator = CAPTChatCoordinator(client: client)
        self.bootstrapper = CAPTRuntimeBootstrapper(profile: profile)
        self.operatorCLI = CAPTOperatorCLI(profile: profile)
    }

    func connect() throws -> CAPTRuntimeIdentitySnapshot {
        let response: [String: Any]
        do {
            response = try client.connect()
        } catch {
            client.disconnect()
            try bootstrapper.start()
            response = try client.connect()
        }
        return CAPTRuntimeControlProjection.identity(response)
    }

    func disconnect() { client.disconnect() }

    /// Connect solely to inspect an existing attempt; never bootstraps a
    /// possibly unavailable runtime or starts a new paid compiler call.
    func connectReadOnly() throws { _ = try client.connect() }

    func piRequestStatus(_ id: String) throws -> [String: Any] {
        let response = try client.query(op: "pi_request_status", payload: ["proposalId": id])
        guard response["ok"] as? Bool == true,
              let result = response["result"] as? [String: Any] else {
            throw CAPTRuntimeClientError.malformedResponse("PI recovery query refused")
        }
        return result
    }

    func identity() throws -> CAPTRuntimeIdentitySnapshot {
        CAPTRuntimeControlProjection.identity(
            try client.query(op: "identity", payload: [:])
        )
    }

    private func capabilities() throws -> [String: Any] {
        try client.query(op: "capabilities", payload: [:])
    }

    func capabilitiesSnapshot() throws -> CAPTRuntimeCapabilitiesSnapshot {
        let response = try capabilities()
        let result = response["result"] as? [String: Any] ?? response
        return CAPTRuntimeControlProjection.capabilities(result)
    }

    func botsSnapshot() throws -> CAPTBotSnapshot {
        let response = try client.query(op: "bots", payload: [:])
        let result = response["result"] as? [String: Any] ?? response
        return CAPTRuntimeControlProjection.bots(result)
    }

    func managedSkillsSnapshot() throws -> CAPTManagedSkillSnapshot {
        let response = try client.query(op: "managed_skills", payload: [:])
        let result = response["result"] as? [String: Any] ?? response
        return try CAPTManagedSkillSnapshot(dictionary: result)
    }

    func installManagedSkill(sourcePath: String, packName: String = "ultimate") throws -> CAPTManagedSkillMutationResult {
        let receipt = try client.command(
            op: "install_managed_skill",
            payload: ["sourcePath": sourcePath, "packName": packName],
            idempotencyKey: "native-skill-install-" + UUID().uuidString.lowercased()
        )
        return try managedSkillMutationResult(receipt, operation: "install")
    }

    func createManagedSkill(
        name: String, description: String, version: String, body: String,
        packName: String = "ultimate"
    ) throws -> CAPTManagedSkillMutationResult {
        let receipt = try client.command(
            op: "create_managed_skill",
            payload: [
                "name": name, "description": description, "version": version,
                "body": body, "packName": packName,
            ],
            idempotencyKey: "native-skill-create-" + UUID().uuidString.lowercased()
        )
        return try managedSkillMutationResult(receipt, operation: "create")
    }

    private func managedSkillMutationResult(
        _ receipt: [String: Any], operation: String
    ) throws -> CAPTManagedSkillMutationResult {
        let status = receipt["status"] as? String ?? ""
        guard status == "accepted" || status == "idempotent" else {
            let detail = receipt["detail"] as? String ?? "runtime rejected managed skill \(operation)"
            throw CAPTRuntimeClientError.malformedResponse(detail)
        }
        guard let result = receipt["result"] as? [String: Any] else {
            throw CAPTRuntimeClientError.malformedResponse(
                "managed skill \(operation) receipt missing result"
            )
        }
        return try CAPTManagedSkillMutationResult(dictionary: result)
    }

    func mediaRoutes() throws -> [CAPTMediaRouteDescriptor] {
        let response = try client.query(op: "media_route_catalog", payload: [:])
        guard response["ok"] as? Bool == true,
              let rows = response["result"] as? [[String: Any]] else {
            throw CAPTRuntimeClientError.malformedResponse("Media route catalog unavailable")
        }
        return try rows.map(CAPTMediaRouteDescriptor.init(dictionary:))
    }

    func prepareMedia(
        adapter: CAPTMediaRouteDescriptor, prompt: String,
        attachments: [CAPTNativeAttachment], maxCostUSD: Double,
        uploadedDriverRunID: String? = nil
    ) throws -> [String: Any] {
        let files: [[String: Any]] = attachments.map {
            ["stagedPath": $0.stagedPath, "sha256": $0.sha256,
             "sizeBytes": $0.sizeBytes, "mediaType": $0.mediaType,
             "originalName": $0.originalName]
        }
        return try mediaCommand(op: "prepare_media_approval",
            payload: [
                "adapterId": adapter.adapterID,
                "operation": adapter.operation,
                "provider": adapter.provider,
                "model": adapter.model,
                "prompt": prompt,
                "files": files,
                "providerNetworkPolicy": "remote_allowed",
                "maxCostUSD": maxCostUSD,
                "uploadedDriverRunId": uploadedDriverRunID ?? "",
            ])
    }

    func approveMedia(_ requestID: String) throws -> [String: Any] {
        try mediaCommand(
            op: "submit_approval_decision",
            payload: ["requestId": requestID, "decision": "approve",
                      "note": "Explicit operator approval for bound media execution"]
        )
    }

    func mediaApprovalState(_ requestID: String) throws -> String {
        let response = try client.query(op: "get_state",
            payload: ["streamId": "human_approval-" + requestID])
        guard response["ok"] as? Bool == true,
              let state = response["result"] as? [String: Any] else {
            throw CAPTRuntimeClientError.malformedResponse("Media approval missing")
        }
        return state["state"] as? String ?? "unknown"
    }

    func submitApprovedMedia(_ requestID: String) throws -> [String: Any] {
        try mediaCommand(op: "submit_approved_media",
            payload: ["requestId": requestID],
            key: "native-media-dispatch-" + requestID)
    }

    func pollMedia(_ requestID: String) throws -> [String: Any] {
        try mediaCommand(op: "poll_media_job", payload: ["requestId": requestID])
    }

    func fetchMedia(_ requestID: String) throws -> [String: Any] {
        try mediaCommand(op: "fetch_media_artifact", payload: ["requestId": requestID])
    }

    func mediaStatus(_ driverRunID: String) throws -> [String: Any] {
        let response = try client.query(op: "media_job_status",
            payload: ["driverRunId": driverRunID])
        guard response["ok"] as? Bool == true,
              let result = response["result"] as? [String: Any] else {
            throw CAPTRuntimeClientError.malformedResponse("Media status unavailable")
        }
        return result
    }

    private func mediaCommand(
        op: String, payload: [String: Any], key: String? = nil
    ) throws -> [String: Any] {
        let receipt = try client.command(
            op: op, payload: payload,
            idempotencyKey: key ?? "native-media-" + UUID().uuidString.lowercased()
        )
        guard let status = receipt["status"] as? String,
              status == "accepted" || status == "idempotent",
              let result = receipt["result"] as? [String: Any] else {
            let error = receipt["detail"] as? String ??
                "Governed media action refused by RuntimeService"
            throw CAPTRuntimeClientError.malformedResponse(error)
        }
        return result
    }

    func historySnapshot() throws -> CAPTHistorySnapshot {
        let aggregateResponse = try client.query(op: "list_aggregates", payload: [:])
        let aggregates = aggregateResponse["result"] as? [[String: Any]] ?? []
        var states: [String: [String: Any]] = [:]
        let relevantKinds: Set<String> = [
            "mission", "task", "driverrun", "claim", "human_approval"
        ]
        for aggregate in aggregates {
            guard let kind = aggregate["kind"] as? String,
                  relevantKinds.contains(kind),
                  let streamID = aggregate["streamId"] as? String else { continue }
            let response = try client.query(
                op: "get_state", payload: ["streamId": streamID]
            )
            if let state = response["result"] as? [String: Any] {
                states[streamID] = state
            }
        }
        let taskStates = aggregates.compactMap { aggregate -> [String: Any]? in
            guard aggregate["kind"] as? String == "task",
                  let stream = aggregate["streamId"] as? String else { return nil }
            return states[stream]
        }
        let missions = aggregates.compactMap { aggregate -> CAPTMissionSummary? in
            guard aggregate["kind"] as? String == "mission",
                  let stream = aggregate["streamId"] as? String,
                  let state = states[stream] else { return nil }
            return CAPTOperatorProjection.mission(state, tasks: taskStates)
        }.reversed()

        let driverRuns = aggregates.compactMap { aggregate -> CAPTDriverRunSummary? in
            guard aggregate["kind"] as? String == "driverrun",
                  let stream = aggregate["streamId"] as? String,
                  let state = states[stream] else { return nil }
            return CAPTOperatorProjection.driverRun(state)
        }.reversed()

        let evidence = aggregates.compactMap { aggregate -> CAPTEvidenceSummary? in
            guard aggregate["kind"] as? String == "claim",
                  let stream = aggregate["streamId"] as? String,
                  let state = states[stream] else { return nil }
            return CAPTOperatorProjection.evidence(state)
        }.reversed()

        let approvals = aggregates.compactMap { aggregate -> CAPTApprovalSummary? in
            guard aggregate["kind"] as? String == "human_approval",
                  let stream = aggregate["streamId"] as? String,
                  let state = states[stream] else { return nil }
            return CAPTOperatorProjection.approval(state)
        }.reversed()

        let eventResponse = try client.query(
            op: "event_timeline", payload: ["after": 0, "limit": 250]
        )
        let rawEvents = eventResponse["result"] as? [[String: Any]] ?? []
        let events = rawEvents.suffix(250).map(CAPTOperatorProjection.event).reversed()
        return CAPTHistorySnapshot(
            missions: Array(missions),
            evidence: Array(evidence),
            approvals: Array(approvals),
            driverRuns: Array(driverRuns),
            events: Array(events)
        )
    }

    func operatorSnapshot() throws -> CAPTOperatorStateSnapshot {
        try CAPTOperatorStateLoader(cli: operatorCLI).load()
    }

    func activateProvider(_ providerID: String) throws -> [CAPTProviderSnapshot] {
        try operatorCLI.activateProvider(providerID)
    }

    func testProvider(_ providerID: String) throws -> [CAPTProviderSnapshot] {
        try operatorCLI.testProvider(providerID)
    }

    func prewarmProvider(providerID: String, modelID: String) throws -> CAPTProviderWarmupSnapshot {
        try operatorCLI.prewarmProvider(providerID: providerID, modelID: modelID)
    }

    func setProviderKeyReference(providerID: String, reference: String) throws -> [CAPTProviderSnapshot] {
        try operatorCLI.setProviderKeyReference(providerID, reference: reference)
    }

    func setDefaultModel(providerID: String, modelID: String) throws -> CAPTModelSelectionSnapshot {
        try operatorCLI.setDefaultModel(providerID: providerID, modelID: modelID)
    }

    func setVerbosity(_ value: String) throws -> String {
        try operatorCLI.setVerbosity(value)
    }

    func memorySnapshot(missionID: String = "") throws -> CAPTMemoryRuntimeSnapshot {
        let policy = try client.query(op: "get_memory_policy", payload: [:])["result"] as? [String: Any] ?? [:]
        let state = try client.query(op: "get_memory_state", payload: ["missionId": missionID])["result"] as? [String: Any] ?? [:]
        return CAPTRuntimeControlProjection.memory(policy: policy, state: state)
    }

    func checkpoint() throws -> CAPTCheckpointSnapshot {
        let receipt = try client.command(op: "checkpoint_runtime", payload: [:], idempotencyKey: "native-checkpoint-" + UUID().uuidString.lowercased())
        guard let snapshot = CAPTRuntimeControlProjection.checkpoint(receipt) else {
            throw CAPTRuntimeClientError.malformedResponse("checkpoint receipt missing result")
        }
        return snapshot
    }

    func resume() throws {
        _ = try client.command(op: "resume_runtime", payload: [:], idempotencyKey: "native-resume-" + UUID().uuidString.lowercased())
    }

    func shutdown() throws {
        _ = try client.command(
            op: "shutdown", payload: [:],
            idempotencyKey: "native-shutdown-" + UUID().uuidString.lowercased()
        )
        client.disconnect()
    }

    func reviewProviderResult(
        driverRunID: String, disposition: String, note: String
    ) throws -> [String: Any] {
        let receipt = try client.command(
            op: "submit_provider_result_review",
            payload: [
                "driverRunId": driverRunID,
                "disposition": disposition,
                "note": note,
            ],
            idempotencyKey: "native-provider-review-" + disposition + "-" + driverRunID
        )
        if let status = receipt["status"] as? String,
           ["rejected", "failed", "denied"].contains(status.lowercased()) {
            throw CAPTRuntimeClientError.malformedResponse(
                (receipt["detail"] as? String) ?? "provider result review rejected"
            )
        }
        return receipt["result"] as? [String: Any] ?? [:]
    }

    func cancelTask(_ taskID: String) throws {
        _ = try client.command(
            op: "cancel_task",
            payload: ["taskId": taskID, "reason": "Operator cancelled from CAPT native macOS surface"],
            idempotencyKey: "native-cancel-task-" + taskID
        )
    }

    func cancelDriverRun(_ driverRunID: String) throws {
        _ = try client.command(
            op: "cancel_driver_run",
            payload: ["driverRunId": driverRunID, "reason": "Operator cancelled from CAPT native macOS surface"],
            idempotencyKey: "native-cancel-run-" + driverRunID
        )
    }

    func updateMemoryPolicy(
        retrieval: Int, compression: Int, checkpoint: Int,
        consolidation: Int, hardStop: Int, modelSafe: Int
    ) throws -> CAPTMemoryRuntimeSnapshot {
        _ = try client.command(
            op: "update_memory_trigger_policy",
            payload: [
                "retrievalTriggerSteps": retrieval,
                "compressionTriggerSteps": compression,
                "checkpointTriggerSteps": checkpoint,
                "consolidationTriggerSteps": consolidation,
                "hardStopTriggerSteps": hardStop,
                "modelSafeLimitSteps": modelSafe,
            ],
            idempotencyKey: "native-memory-policy-" + UUID().uuidString.lowercased()
        )
        return try memorySnapshot()
    }

    func claimReview(claimID: String, statement: String) throws -> CAPTClaimReviewSnapshot {
        let guardResponse = try client.query(
            op: "claimguard", payload: ["statement": statement, "claimId": claimID]
        )
        let verificationResponse = try client.query(
            op: "verification", payload: ["claimId": claimID]
        )
        return CAPTRuntimeControlProjection.claimReview(
            claimID: claimID,
            guardResult: guardResponse["result"] as? [String: Any] ?? guardResponse,
            verification: verificationResponse["result"] as? [String: Any] ?? verificationResponse
        )
    }

    func decideApproval(requestID: String, decision: String) throws {
        _ = try client.command(
            op: "submit_approval_decision",
            payload: [
                "requestId": requestID,
                "decision": decision,
                "note": "Decision from CAPT native approval queue"
            ],
            idempotencyKey: "native-queue-" + decision + "-" + requestID
        )
    }

    func compileProposal(
        original: String,
        targetRoot: String,
        provider: String,
        model: String,
        promptIntelligence: String,
        developmentMode: Bool = false,
        reasoningEffort: String = "",
        remoteCompilationAuthorized: Bool = false,
        piRequestID: String? = nil
    ) throws -> CAPTPromptProposal {
        try coordinator.compileProposal(
            original: original, targetRoot: targetRoot, provider: provider, model: model,
            promptIntelligence: promptIntelligence,
            developmentMode: developmentMode,
            reasoningEffort: reasoningEffort,
            remoteCompilationAuthorized: remoteCompilationAuthorized,
            piRequestID: piRequestID
        )
    }

    func requestApproval(
        proposal: CAPTPromptProposal,
        selection: CAPTPromptSelection,
        editedPrompt: String = "",
        missionID: String? = nil,
        managedSkillNames: [String]? = nil,
        autoSelectSkills: Bool = true,
        cohortSpec: [String: Any]? = nil,
        authoritySettings: CAPTExecutionAuthoritySettings = .default
    ) throws -> CAPTPendingApproval {
        try coordinator.requestApproval(
            proposal: proposal, selection: selection, editedPrompt: editedPrompt,
            missionID: missionID, managedSkillNames: managedSkillNames,
            autoSelectSkills: autoSelectSkills, cohortSpec: cohortSpec,
            authoritySettings: authoritySettings
        )
    }

    func cancelProposal(_ proposal: CAPTPromptProposal) throws {
        try coordinator.cancelProposal(proposal)
    }

    func proposalState(_ proposalID: String) throws -> CAPTPromptProposal {
        try coordinator.proposalState(proposalID)
    }

    func answerQuestions(_ proposal: CAPTPromptProposal, answers: [String: String]) throws -> CAPTPromptProposal {
        try coordinator.answerQuestions(proposal, answers: answers, resume: false)
    }

    func resumeCompilation(_ proposal: CAPTPromptProposal, acknowledgeIndeterminate: Bool) throws -> CAPTPromptProposal {
        try coordinator.resumeCompilation(proposal, acknowledgeIndeterminate: acknowledgeIndeterminate)
    }

    func enableSoftwareDevelopment(_ proposal: CAPTPromptProposal) throws -> CAPTPromptProposal {
        try coordinator.enableSoftwareDevelopment(proposal)
    }

    func requestApproval(
        objective: String,
        targetRoot: String,
        provider: String,
        model: String,
        reasoningEffort: String = "",
        missionID: String? = nil,
        authoritySettings: CAPTExecutionAuthoritySettings = .default
    ) throws -> CAPTPendingApproval {
        try coordinator.requestApproval(
            objective: objective,
            targetRoot: targetRoot,
            provider: provider,
            model: model,
            reasoningEffort: reasoningEffort,
            missionID: missionID,
            authoritySettings: authoritySettings
        )
    }

    func deny(_ pending: CAPTPendingApproval) throws {
        try coordinator.deny(pending)
    }

    func approveAndRun(_ pending: CAPTPendingApproval) throws -> CAPTExecutionResult {
        try coordinator.approveAndRun(pending)
    }

    func prepareCouncilCohort(
        _ review: CAPTCouncilReview, index: Int
    ) throws -> CAPTCouncilCohort {
        try CAPTCouncilCoordinator(client: client).requestApproval(review, at: index)
    }

    func councilCohortState(_ cohort: CAPTCouncilCohort) throws -> CAPTCouncilCohort {
        try CAPTCouncilCoordinator(client: client).refreshState(cohort)
    }

    func decideCouncilCohort(
        _ cohort: CAPTCouncilCohort, approve: Bool
    ) throws -> CAPTCouncilCohort {
        try CAPTCouncilCoordinator(client: client).decide(cohort, approve: approve)
    }

    func registerBot(_ draft: CAPTBotDraft) throws -> String {
        try CAPTBotRegistration(client: client).register(draft)
    }

    func runCouncil(_ review: CAPTCouncilReview) throws -> String {
        try CAPTCouncilCoordinator(client: client).run(review)
    }

    func readRuntimeQuery(operation: String, payloadJSON: String) throws -> String {
        try CAPTRuntimeQueryExplorer(client: client).perform(
            operation: operation, payloadJSON: payloadJSON
        )
    }
}
