import Foundation

public struct CAPTNativeChatWorkspace: Equatable, Sendable {
    public private(set) var sessions: [CAPTNativeSession]
    public private(set) var activeSessionID: UUID?
    private var flows: [UUID: CAPTChatFlow]

    public init(
        sessions: [CAPTNativeSession] = [],
        activeSessionID: UUID? = nil,
        now: Date = Date()
    ) {
        self.sessions = sessions.sorted { $0.updatedAt > $1.updatedAt }
        self.activeSessionID = activeSessionID
        self.flows = Dictionary(uniqueKeysWithValues: sessions.map {
            ($0.id, CAPTChatFlow(pending: $0.pendingApproval, proposal: $0.promptProposal, now: now))
        })
    }

    public var activeSession: CAPTNativeSession? {
        guard let activeSessionID else { return nil }
        return session(activeSessionID)
    }

    public var activePendingApproval: CAPTPendingApproval? {
        activeSession?.pendingApproval
    }

    public var activePromptProposal: CAPTPromptProposal? {
        activeSession?.promptProposal
    }

    public var activeFlow: CAPTChatFlow {
        guard let activeSessionID else { return CAPTChatFlow() }
        return flow(for: activeSessionID)
    }

    public func session(_ id: UUID) -> CAPTNativeSession? {
        sessions.first(where: { $0.id == id })
    }

    public func flow(for id: UUID) -> CAPTChatFlow {
        flows[id] ?? CAPTChatFlow(
            pending: session(id)?.pendingApproval, proposal: session(id)?.promptProposal
        )
    }

    public mutating func mergeRestoredSessions(
        _ restored: [CAPTNativeSession],
        now: Date = Date()
    ) {
        var knownIDs = Set(sessions.map(\.id))
        for restoredSession in restored {
            guard !knownIDs.contains(restoredSession.id) else { continue }
            sessions.append(restoredSession)
            flows[restoredSession.id] = CAPTChatFlow(
                pending: restoredSession.pendingApproval,
                proposal: restoredSession.promptProposal,
                now: now
            )
            knownIDs.insert(restoredSession.id)
        }
        sessions.sort { $0.updatedAt > $1.updatedAt }
    }

    @discardableResult
    public mutating func newChat(
        id: UUID = UUID(),
        provider: String,
        model: String,
        targetRoot: String
    ) -> UUID {
        let welcome = CAPTChatMessage(
            role: .system,
            text: "New governed CAPT chat ready."
        )
        let chat = CAPTNativeSession(
            id: id,
            title: "New Chat",
            messages: [welcome],
            provider: provider,
            model: model,
            targetRoot: targetRoot,
            pendingApproval: nil
        )
        sessions.insert(chat, at: 0)
        activeSessionID = id
        flows[id] = CAPTChatFlow()
        return id
    }

    @discardableResult
    public mutating func activate(
        _ id: UUID,
        now: Date = Date()
    ) -> Bool {
        guard session(id) != nil else { return false }
        activeSessionID = id
        if flows[id] == nil {
            flows[id] = CAPTChatFlow(
                pending: session(id)?.pendingApproval, proposal: session(id)?.promptProposal, now: now
            )
        }
        reconcileApprovalValidity(for: id, now: now)
        return true
    }

    /// Persist one council per originating chat, including partial approvals.
    @discardableResult
    public mutating func updateCouncil(_ review: CAPTCouncilReview, for id: UUID) -> Bool {
        guard let index = index(of: id) else { return false }
        if sessions[index].councilReview == nil {
            sessions[index].messages.append(CAPTChatMessage(role: .user, text: review.objective))
        }
        sessions[index].councilReview = review
        sessions[index].updatedAt = Date()
        if sessions[index].title == "New Chat" {
            sessions[index].title = String(review.objective.prefix(72))
        }
        return true
    }

    @discardableResult
    public mutating func setActiveCohortVessels(_ count: Int?) -> Bool {
        if let count, !(1...1000).contains(count) { return false }
        guard let id = activeSessionID,
              let index = index(of: id),
              sessions[index].promptProposal == nil,
              sessions[index].pendingApproval == nil,
              !flow(for: id).isBusy else { return false }
        sessions[index].cohortVessels = count
        sessions[index].updatedAt = Date()
        return true
    }

    @discardableResult
    public mutating func beginPrompt(
        _ objective: String,
        provider: String,
        model: String,
        targetRoot: String,
        piRequestID: String? = nil
    ) -> UUID? {
        let trimmed = objective.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !trimmed.isEmpty,
              let id = activeSessionID,
              let index = index(of: id),
              sessions[index].pendingApproval == nil,
              sessions[index].promptProposal == nil,
              (sessions[index].attachments ?? []).isEmpty else { return nil }

        var currentFlow = flow(for: id)
        guard currentFlow.canCompose else { return nil }

        if sessions[index].title == "New Chat" {
            sessions[index].title = String(trimmed.prefix(72))
        }
        sessions[index].provider = provider
        sessions[index].model = model
        sessions[index].targetRoot = targetRoot
        sessions[index].piRequestID = piRequestID
        sessions[index].messages.append(CAPTChatMessage(role: .user, text: trimmed))
        sessions[index].updatedAt = Date()
        currentFlow.beginCompilation()
        flows[id] = currentFlow
        return id
    }

    public mutating func receiveProposal(
        _ proposal: CAPTPromptProposal,
        for id: UUID,
        generation: String? = nil
    ) {
        guard let index = index(of: id) else { return }
        guard proposalMatchesConfiguration(proposal, session: sessions[index]) else {
            supersedeProposalOrApproval(for: id)
            return
        }
        sessions[index].promptProposal = proposal
        sessions[index].proposalAuthority = generation.map {
            CAPTProposalAuthority(verdict: .confirmed, proposalID: proposal.proposalID,
                                  revision: proposal.revision, generation: $0)
        }
        sessions[index].piRequestID = nil
        sessions[index].updatedAt = Date()
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: "CAPT Prompt Intelligence produced a reviewable proposal. No execution is authorized yet.",
            authorityState: "proposal_review"
        ))
        var currentFlow = flow(for: id)
        currentFlow.proposalPrepared(proposal)
        flows[id] = currentFlow
    }

    /// Replaces the reviewed proposal with a persisted snapshot of the SAME
    /// proposal (answers, resume, software toggle, reconnect refresh).
    /// Council P0-2 rules: a strictly newer revision is adopted; an equal
    /// revision is adopted only when it is byte-identical in status and
    /// prompt digest, and otherwise marks the revision indeterminate; an older
    /// revision (a delayed reply) is never adopted and never reopens anything.
    /// When `generation` is given and differs from `currentGeneration`, the
    /// reply came from an earlier connection and is ignored. Never adopts a
    /// different proposal and never touches a session already in approval.
    /// Returns true when the snapshot was adopted.
    @discardableResult
    public mutating func refreshProposal(
        _ proposal: CAPTPromptProposal,
        for id: UUID,
        generation: String? = nil,
        currentGeneration: String? = nil
    ) -> Bool {
        guard let index = index(of: id),
              let current = sessions[index].promptProposal,
              current.proposalID == proposal.proposalID,
              sessions[index].pendingApproval == nil else { return false }
        if let generation, generation != currentGeneration { return false }
        if proposal.revision < current.revision { return false }
        if proposal.revision == current.revision,
           current.status != proposal.status || current.proposedPromptDigest != proposal.proposedPromptDigest {
            if let generation {
                sessions[index].proposalAuthority = CAPTProposalAuthority(
                    verdict: .indeterminate, proposalID: current.proposalID, revision: current.revision,
                    generation: generation,
                    detail: "The runtime reported two different states for revision \(current.revision). Refresh before acting."
                )
            }
            return false
        }
        let changed = current.revision != proposal.revision || current.status != proposal.status
        sessions[index].promptProposal = proposal
        sessions[index].updatedAt = Date()
        if let generation {
            sessions[index].proposalAuthority = CAPTProposalAuthority(
                verdict: .confirmed, proposalID: proposal.proposalID, revision: proposal.revision,
                generation: generation
            )
        } else if sessions[index].proposalAuthority?.revision != proposal.revision {
            sessions[index].proposalAuthority = nil
        }
        if changed {
            var text = "Runtime compilation status: " + proposal.status
            if let pass = proposal.passSession {
                text += " (intent \(pass.intentPasses)/3, FORGE \(pass.forgePasses)/3, SIGMA \(pass.sigmaPasses)/3)"
            }
            text += proposal.isReadyForApproval ? "." : ". Not ready for approval."
            sessions[index].messages.append(CAPTChatMessage(
                role: .system, text: text, authorityState: "proposal_review"
            ))
        }
        var currentFlow = flow(for: id)
        if proposal.isActive { currentFlow.proposalPrepared(proposal) }
        flows[id] = currentFlow
        return true
    }

    /// Records that the runtime could not confirm the session's proposal on
    /// this connection (no record, or the read failed). Read-only: nothing is
    /// compiled, answered, resumed or resent.
    public mutating func markProposalUnconfirmed(
        for id: UUID, verdict: CAPTProposalAuthority.Verdict, generation: String, detail: String
    ) {
        guard verdict != .confirmed,
              let index = index(of: id),
              let current = sessions[index].promptProposal else { return }
        sessions[index].proposalAuthority = CAPTProposalAuthority(
            verdict: verdict, proposalID: current.proposalID, revision: current.revision,
            generation: generation, detail: detail
        )
    }

    public func proposalReadiness(for id: UUID, generation: String?) -> CAPTProposalReadiness {
        let s = session(id)
        return CAPTProposalReadinessResolver.classify(
            proposal: s?.promptProposal, authority: s?.proposalAuthority, generation: generation
        )
    }

    /// Adds local-only user-selected file metadata. This does not modify the
    /// governed request, invoke any provider or authorize filesystem tools.
    @discardableResult
    public mutating func addLocalAttachment(
        _ item: CAPTNativeAttachment, for id: UUID
    ) -> Bool {
        guard let index = index(of: id),
              flow(for: id).canCompose,
              (sessions[index].attachments ?? []).count < 16 else { return false }
        if sessions[index].attachments == nil { sessions[index].attachments = [] }
        sessions[index].attachments?.append(item)
        sessions[index].updatedAt = Date()
        return true
    }

    @discardableResult
    public mutating func removeLocalAttachment(
        _ id: UUID, from sessionID: UUID
    ) -> CAPTNativeAttachment? {
        guard let index = index(of: sessionID),
              flow(for: sessionID).canCompose,
              let position = sessions[index].attachments?.firstIndex(where: { $0.id == id })
        else { return nil }
        let removed = sessions[index].attachments?.remove(at: position)
        sessions[index].updatedAt = Date()
        return removed
    }

    @discardableResult
    public mutating func bindMediaApproval(
        requestID: String, driverRunID: String, for sessionID: UUID
    ) -> Bool {
        guard let index = index(of: sessionID),
              sessions[index].mediaApprovalRequestID == nil else { return false }
        sessions[index].mediaApprovalRequestID = requestID
        sessions[index].mediaDriverRunID = driverRunID
        sessions[index].updatedAt = Date()
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: "Media HumanApproval requested: " + requestID +
                ". Exact asset bytes and route are frozen; no provider call yet.",
            authorityState: "media_approval_requested"
        ))
        return true
    }

    @discardableResult
    public mutating func bindMediaReferenceApproval(
        requestID: String, driverRunID: String, for sessionID: UUID
    ) -> Bool {
        guard let index = index(of: sessionID),
              sessions[index].mediaApprovalRequestID != nil,
              sessions[index].mediaUploadedDriverRunID == nil,
              let uploadRun = sessions[index].mediaDriverRunID else { return false }
        sessions[index].mediaUploadedDriverRunID = uploadRun
        sessions[index].mediaApprovalRequestID = requestID
        sessions[index].mediaDriverRunID = driverRunID
        sessions[index].updatedAt = Date()
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: "Separate file-reference HumanApproval requested: " + requestID +
                ". The original upload run " + uploadRun +
                " remains durable; no model consumption authorized yet.",
            authorityState: "media_file_reference_approval_requested"
        ))
        return true
    }

    public mutating func addMediaResult(
        _ details: [String: Any], for sessionID: UUID
    ) {
        guard let index = index(of: sessionID) else { return }
        let state = details["state"] as? String ?? "indeterminate"
        if state != "completed" { return }
        // Strictly a provider artifact CANDIDATE, not a human verification.
        let representation = (try? JSONSerialization.data(
            withJSONObject: ["artifactCandidate": details["artifactCandidate"] ?? [:]],
            options: [.sortedKeys]
        )).flatMap { String(data: $0, encoding: .utf8) }
        let driverID = details["driverRunId"] as? String ?? ""
        if sessions[index].messages.contains(where: {
            $0.authorityState == "unverified_media_" + driverID
        }) { return }
        let assistantText = details["resultText"] as? String ??
            "Generated media is available for local preview; independent verification is still pending."
        sessions[index].messages.append(CAPTChatMessage(
            role: .assistant,
            text: assistantText,
            authorityState: "unverified_media_" + driverID,
            executionDetailsJSON: representation
        ))
        sessions[index].updatedAt = Date()
    }

    public mutating func failProposalRequest(message: String, for id: UUID) {
        guard let index = index(of: id) else { return }
        sessions[index].promptProposal = nil
        var currentFlow = flow(for: id)
        currentFlow.proposalFailed(message: message)
        flows[id] = currentFlow
        sessions[index].messages.append(CAPTChatMessage(
            role: .system, text: message, authorityState: "proposal_error"
        ))
        sessions[index].updatedAt = Date()
    }

    public mutating func beginProposalApproval(for id: UUID) -> CAPTPromptProposal? {
        guard let index = index(of: id),
              sessions[index].pendingApproval == nil,
              let proposal = sessions[index].promptProposal, proposal.isActive else { return nil }
        var currentFlow = flow(for: id)
        guard currentFlow.phase == .reviewingProposal else { return nil }
        currentFlow.beginApprovalRequest()
        flows[id] = currentFlow
        return proposal
    }

    public mutating func completeProposalCancellation(for id: UUID) {
        guard let index = index(of: id) else { return }
        sessions[index].promptProposal = nil
        sessions[index].pendingApproval = nil
        sessions[index].messages.append(CAPTChatMessage(
            role: .system, text: "Prompt proposal cancelled. No execution was authorized.",
            authorityState: "proposal_cancelled"
        ))
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        currentFlow.reset()
        flows[id] = currentFlow
    }

    public mutating func receiveApproval(
        _ pending: CAPTPendingApproval,
        for id: UUID,
        now: Date = Date()
    ) {
        guard let index = index(of: id) else { return }
        guard approvalMatchesConfiguration(pending, session: sessions[index]),
              approvalMatchesProposal(pending, session: sessions[index]) else {
            supersedeProposalOrApproval(for: id)
            return
        }
        sessions[index].pendingApproval = pending
        if sessions[index].missionID == nil {
            sessions[index].missionID = pending.missionID
        }
        sessions[index].updatedAt = Date()

        switch pending.validity(at: now) {
        case .valid:
            sessions[index].messages.append(CAPTChatMessage(
                role: .system,
                text: "CAPT prepared a bound execution. Review and approve before dispatch.",
                authorityState: "approval_required"
            ))
            var currentFlow = flow(for: id)
            currentFlow.approvalPrepared(pending, now: now)
            flows[id] = currentFlow
        case .expired:
            expireApproval(for: id, pending: pending)
        case .unknown:
            quarantineUnknownApproval(for: id, pending: pending)
        }
    }

    public mutating func failApprovalRequest(
        message: String,
        for id: UUID
    ) {
        guard let index = index(of: id) else { return }
        var currentFlow = flow(for: id)
        currentFlow.approvalRequestFailed(message: message)
        flows[id] = currentFlow
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: message,
            authorityState: "error"
        ))
        sessions[index].updatedAt = Date()
    }

    public mutating func beginExecution(
        for id: UUID,
        now: Date = Date()
    ) -> CAPTPendingApproval? {
        guard let index = index(of: id),
              let pending = sessions[index].pendingApproval else { return nil }

        switch pending.validity(at: now) {
        case .valid:
            break
        case .expired:
            expireApproval(for: id, pending: pending)
            return nil
        case .unknown:
            quarantineUnknownApproval(for: id, pending: pending)
            return nil
        }

        var currentFlow = flow(for: id)
        guard !currentFlow.isBusy else { return nil }
        currentFlow.beginExecution(pending)
        flows[id] = currentFlow
        return pending
    }

    public mutating func completeExecution(
        text: String,
        taskState: String,
        driverRunID: String? = nil,
        executionDetailsJSON: String? = nil,
        for id: UUID
    ) {
        guard let index = index(of: id) else { return }
        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        sessions[index].verificationDriverRunID = taskState == "awaiting_verification" ? driverRunID : nil
        sessions[index].messages.append(CAPTChatMessage(
            role: .assistant,
            text: text,
            authorityState: taskState,
            executionDetailsJSON: executionDetailsJSON
        ))
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        currentFlow.executionCompleted(taskState: taskState)
        flows[id] = currentFlow
    }

    public mutating func completeVerification(accepted: Bool, for id: UUID) {
        guard let index = index(of: id) else { return }
        sessions[index].verificationDriverRunID = nil
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: accepted
                ? "Human review verified the provider result; ClaimGuard accepted the completion claim."
                : "Human review rejected the provider result; ClaimGuard rejected the completion claim.",
            authorityState: accepted ? "succeeded" : "failed"
        ))
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        currentFlow.reset()
        flows[id] = currentFlow
    }

    @discardableResult
    public mutating func failExecution(
        message: String,
        for id: UUID
    ) -> CAPTApprovalFailureDisposition {
        guard let index = index(of: id) else { return .retryable }
        let pending = sessions[index].pendingApproval
        var currentFlow = flow(for: id)
        let disposition = currentFlow.executionFailed(
            message: message,
            pending: pending
        )
        flows[id] = currentFlow

        if disposition.isTerminalForLocalActionCursor {
            sessions[index].pendingApproval = nil
            sessions[index].promptProposal = nil
        }

        let rendered = Self.failurePresentation(
            disposition: disposition,
            runtimeMessage: message
        )
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: rendered.text,
            authorityState: rendered.authorityState
        ))
        sessions[index].updatedAt = Date()
        return disposition
    }

    public mutating func completeDenial(for id: UUID) {
        guard let index = index(of: id) else { return }
        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: "Execution denied. No model dispatch was authorized.",
            authorityState: "denied"
        ))
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        currentFlow.reset()
        flows[id] = currentFlow
    }

    public mutating func updateConfiguration(
        for id: UUID,
        provider: String,
        model: String,
        targetRoot: String
    ) {
        guard let index = index(of: id) else { return }
        let changed = sessions[index].provider != provider ||
            sessions[index].model != model ||
            sessions[index].targetRoot != targetRoot
        sessions[index].provider = provider
        sessions[index].model = model
        sessions[index].targetRoot = targetRoot
        sessions[index].updatedAt = Date()
        if changed, sessions[index].pendingApproval != nil || sessions[index].promptProposal != nil ||
            [.compilingProposal, .reviewingProposal, .requestingApproval].contains(flow(for: id).phase) {
            supersedeProposalOrApproval(for: id)
        }
    }

    public mutating func updateActiveConfiguration(
        provider: String,
        model: String,
        targetRoot: String
    ) {
        guard let id = activeSessionID else { return }
        updateConfiguration(
            for: id, provider: provider, model: model, targetRoot: targetRoot
        )
    }

    public mutating func reconcileActiveApprovalValidity(now: Date = Date()) {
        guard let id = activeSessionID else { return }
        reconcileApprovalValidity(for: id, now: now)
    }

    public mutating func invalidateActiveAuthority(reason: String) {
        guard let id = activeSessionID, let index = index(of: id) else { return }
        let currentFlow = flow(for: id)
        let hasBoundWork = sessions[index].pendingApproval != nil ||
            sessions[index].promptProposal != nil ||
            [.compilingProposal, .reviewingProposal, .requestingApproval].contains(currentFlow.phase)
        guard hasBoundWork else { return }

        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        let message = reason.isEmpty
            ? "Execution authority settings changed. Submit the prompt again to bind a fresh approval."
            : reason + " Submit the prompt again to bind a fresh approval."
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: message,
            authorityState: "authority_settings_superseded"
        ))
        sessions[index].updatedAt = Date()
        var nextFlow = currentFlow
        nextFlow.approvalSuperseded(message: message)
        flows[id] = nextFlow
    }


    private mutating func reconcileApprovalValidity(
        for id: UUID,
        now: Date
    ) {
        guard let pending = session(id)?.pendingApproval else { return }
        guard let current = session(id), approvalMatchesConfiguration(pending, session: current) else {
            supersedeProposalOrApproval(for: id)
            return
        }
        switch pending.validity(at: now) {
        case .valid:
            return
        case .expired:
            expireApproval(for: id, pending: pending)
        case .unknown:
            quarantineUnknownApproval(for: id, pending: pending)
        }
    }

    private mutating func expireApproval(
        for id: UUID,
        pending: CAPTPendingApproval
    ) {
        guard let index = index(of: id) else { return }
        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        let message = "Prompt approval expired. Submit the prompt again to mint a fresh approval."
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: message,
            authorityState: "approval_expired"
        ))
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        _ = currentFlow.executionFailed(
            message: "PROMPT_APPROVAL_EXPIRED: \(message)",
            pending: pending
        )
        flows[id] = currentFlow
    }

    private mutating func quarantineUnknownApproval(
        for id: UUID,
        pending: CAPTPendingApproval
    ) {
        guard let index = index(of: id) else { return }
        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        let message = "Approval validity is unavailable for this cached request. Submit the prompt again to mint a fresh approval."
        sessions[index].messages.append(CAPTChatMessage(
            role: .system,
            text: message,
            authorityState: "approval_stale"
        ))
        sessions[index].updatedAt = Date()
        flows[id] = CAPTChatFlow(pending: pending)
    }

    private func approvalMatchesConfiguration(
        _ pending: CAPTPendingApproval,
        session: CAPTNativeSession
    ) -> Bool {
        pending.provider == session.provider &&
            pending.model == session.model &&
            pending.targetRoot == session.targetRoot
    }

    private func proposalMatchesConfiguration(
        _ proposal: CAPTPromptProposal,
        session: CAPTNativeSession
    ) -> Bool {
        proposal.targetRoot == session.targetRoot &&
            (proposal.provider == nil || proposal.provider == session.provider) &&
            (proposal.model == nil || proposal.model == session.model)
    }

    private func approvalMatchesProposal(
        _ pending: CAPTPendingApproval,
        session: CAPTNativeSession
    ) -> Bool {
        guard let proposalID = pending.proposalID else { return true }
        return proposalID == session.promptProposal?.proposalID &&
            pending.proposalRevision == session.promptProposal?.revision
    }

    private mutating func supersedeProposalOrApproval(for id: UUID) {
        guard let index = index(of: id) else { return }
        let hadProposal = sessions[index].promptProposal != nil ||
            [.compilingProposal, .reviewingProposal].contains(flow(for: id).phase)
        sessions[index].pendingApproval = nil
        sessions[index].promptProposal = nil
        let message = "Pending prompt proposal/approval retired because its bound provider, model, or target changed. Submit the prompt again to compile a fresh proposal."
        let authority = hadProposal ? "proposal_superseded" : "approval_superseded"
        if sessions[index].messages.last?.authorityState != authority {
            sessions[index].messages.append(CAPTChatMessage(
                role: .system,
                text: message,
                authorityState: authority
            ))
        }
        sessions[index].updatedAt = Date()
        var currentFlow = flow(for: id)
        currentFlow.approvalSuperseded(message: message)
        flows[id] = currentFlow
    }

    private func index(of id: UUID) -> Int? {
        sessions.firstIndex(where: { $0.id == id })
    }

    private static func failurePresentation(
        disposition: CAPTApprovalFailureDisposition,
        runtimeMessage: String
    ) -> (text: String, authorityState: String) {
        switch disposition {
        case .expired:
            return (
                "Prompt approval expired. Submit the prompt again to mint a fresh approval. Runtime detail: \(runtimeMessage)",
                "approval_expired"
            )
        case .consumed:
            return (
                "This approval was already consumed and cannot be reused. Submit the prompt again for a fresh governed execution. Runtime detail: \(runtimeMessage)",
                "approval_consumed"
            )
        case .denied:
            return (
                "This approval is no longer actionable because it was denied. Submit the prompt again if you want a new execution. Runtime detail: \(runtimeMessage)",
                "denied"
            )
        case .retryable:
            return (runtimeMessage, "error")
        }
    }
}
