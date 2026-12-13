import SwiftUI
import AppKit
import QuickLook
import CAPTCoreDesktop

struct ChatView: View {
    @ObservedObject var store: CAPTOperatorStore
    @State private var draft = ""
    @State private var verificationNote = ""
    // Bound the mounted transcript views. Retain every message in the
    // encrypted session store and reveal earlier pages only on demand.
    @State private var visibleMessageLimit = 40
    @State private var showMediaWorkbench = false

    var body: some View {
        VStack(spacing: 0) {
            ChatContextRail(store: store)
            InversionDivider()

            ScrollViewReader { proxy in
                ScrollView {
                    VStack(spacing: 15) {
                        if !store.messages.isEmpty {
                            HStack(alignment: .top, spacing: 12) {
                                VStack(alignment: .leading, spacing: 6) {
                                    Text("GOVERNED WORKSPACE")
                                        .font(.caption2.weight(.semibold))
                                        .tracking(1.2)
                                        .foregroundStyle(.secondary)
                                    Text(store.activeSessionTitle)
                                        .font(.title2.weight(.semibold))
                                        .lineLimit(2)
                                    Text("Execution identity, runtime evidence, and human authority remain separate.")
                                        .font(.caption)
                                        .foregroundStyle(.secondary)
                                }
                                Spacer(minLength: 0)
                                if let proposal = store.promptProposal {
                                    InversionStatusBadge(proposal.status,
                                        tone: proposal.isApprovalSelectable ? .neutral : .warning)
                                }
                            }
                            .padding(17)
                            .frame(maxWidth: .infinity, alignment: .leading)
                            .background(Color(nsColor: .controlBackgroundColor),
                                in: RoundedRectangle(cornerRadius: 11, style: .continuous))
                            .overlay {
                                RoundedRectangle(cornerRadius: 11, style: .continuous)
                                    .strokeBorder(Color.primary.opacity(0.10), lineWidth: 1)
                            }
                        }
                        if store.messages.count > visibleMessageLimit {
                            Button("Show older messages (\(store.messages.count - visibleMessageLimit) hidden)") {
                                visibleMessageLimit += 40
                            }
                            .buttonStyle(.bordered)
                            .accessibilityIdentifier("chat-show-older-messages")
                        }
                        ForEach(CAPTTranscriptWindow.visible(store.messages, limit: visibleMessageLimit)) { message in
                            MessageRow(message: message, artifactRoots: [
                                URL(fileURLWithPath: store.targetRoot),
                                URL(fileURLWithPath: store.runtimeStateDirectory)
                            ])
                                .id(message.id)
                        }

                        if store.activePIRequestID != nil,
                           store.promptProposal == nil {
                            HStack {
                                Label("PI request awaiting reconciliation", systemImage: "arrow.clockwise.circle")
                                    .font(.caption)
                                Spacer()
                                Button("Check original PI request") { store.recoverPIRequest() }
                                    .disabled(store.piRecoveryBusy)
                                    .buttonStyle(.bordered)
                                    .accessibilityIdentifier("pi-recover-original-request")
                            }
                            if let message = store.piRecoveryMessage {
                                Text(message).font(.caption).textSelection(.enabled)
                            }
                        }

                        if store.activeChatFlow.phase == .compilingProposal {
                            ChatProgressCard(
                                title: "Compiling Prompt Intelligence",
                                detail: "CAPT is running the governed prompt stage chain before any HumanApproval exists.",
                                tone: .violet
                            )
                            Button("Stop waiting for PI") {
                                store.abandonCompilingProposal()
                            }
                            .buttonStyle(.bordered)
                            .help("Abandon this local wait. A remote compiler request may continue; no model execution is approved.")
                            .id("chat-compiling-proposal")
                        }

                        if let proposal = store.promptProposal,
                           store.activeChatFlow.showsProposalControls {
                            PromptProposalCard(
                                proposal: proposal,
                                isBusy: store.isActiveChatBusy,
                                select: { selection, edited in
                                    store.selectPromptProposal(selection, editedPrompt: edited)
                                },
                                cancel: store.cancelPromptProposal,
                                passBusy: store.passCommandBusy,
                                passMessage: store.passCommandMessage,
                                answer: { store.answerPassQuestions($0) },
                                resume: { store.resumePassCompilation() },
                                enableSoftware: store.enablePassSoftwareDevelopment,
                                readiness: store.activeProposalReadiness
                            )
                            .id("prompt-proposal-" + proposal.proposalID)
                        }

                        if store.activeChatFlow.phase == .requestingApproval {
                            ChatProgressCard(
                                title: "Binding HumanApproval",
                                detail: "Prompt, provider, model, target, skills, context, and execution authority are being frozen into one approval identity.",
                                tone: .amber
                            )
                            .id("chat-requesting-approval")
                        }

                        if let pending = store.pendingApproval {
                            ApprovalCard(
                                pending: pending,
                                isBusy: store.isActiveChatBusy,
                                approve: store.approvePending,
                                deny: store.denyPending
                            )
                            .id("pending-approval")
                        }

                        if store.activeChatFlow.phase == .executing {
                            ChatProgressCard(
                                title: "Executing approved task",
                                detail: "The exact bound execution is running through CAPT RuntimeService. Model output remains evidence until independently verified.",
                                tone: .cyan
                            )
                            .id("chat-executing")
                        }

                        if store.activeChatFlow.phase == .awaitingVerification,
                           let driverRunID = store.verificationDriverRunID {
                            HumanVerificationCard(
                                driverRunID: driverRunID,
                                note: $verificationNote,
                                isBusy: store.isBusy,
                                accept: {
                                    store.reviewProviderResult(
                                        disposition: "accept", note: verificationNote
                                    )
                                },
                                reject: {
                                    store.reviewProviderResult(
                                        disposition: "reject", note: verificationNote
                                    )
                                }
                            )
                            .id("human-verification-" + driverRunID)
                        }
                    }
                    .padding(.horizontal, 20)
                    .padding(.vertical, 20)
                    .frame(maxWidth: 1160)
                    .frame(maxWidth: .infinity)
                }
                .onChange(of: store.messages.count) { _ in
                    if let id = store.messages.last?.id {
                        proxy.scrollTo(id, anchor: .bottom)
                    }
                }
                .onChange(of: store.pendingApproval?.requestID) { requestID in
                    guard requestID != nil else { return }
                    DispatchQueue.main.async {
                        proxy.scrollTo("pending-approval", anchor: .center)
                    }
                }
            }

            InversionDivider()
            CouncilReviewView(store: store, draft: $draft)
            HStack {
                Button {
                    showMediaWorkbench.toggle()
                } label: {
                    Label("Media I/O", systemImage: "photo.stack")
                }
                .buttonStyle(.bordered)
                .controlSize(.small)
                .accessibilityIdentifier("media-open-workbench")
                Spacer()
                if !store.activeChatAttachments.isEmpty {
                    Text("Local attachments require governed media execution")
                        .font(.caption2).foregroundStyle(.orange)
                }
            }
            .padding(.horizontal, 18)
            if showMediaWorkbench || !store.activeChatAttachments.isEmpty ||
               store.activeMediaApprovalID != nil {
                MediaWorkbenchView(store: store, draft: $draft)
                    .padding(.horizontal, 18)
            }
            ComposerView(
                draft: $draft,
                promptIntelligence: $store.promptIntelligence,
                developmentMode: Binding(
                    get: { store.developmentMode }, set: { store.setDevelopmentMode($0) }
                ),
                cohortEnabled: Binding(
                    get: { store.cohortEnabled }, set: { store.setCohortEnabled($0) }
                ),
                vesselsPerCohort: Binding(
                    get: { store.vesselsPerCohort }, set: { store.setVesselsPerCohort($0) }
                ),
                reasoningEffort: Binding(
                    get: { store.reasoningEffort },
                    set: { store.setReasoningEffort($0) }
                ),
                remotePromptCompilationAllowed: Binding(
                    get: { store.authoritySettings.remotePromptCompilationAllowed },
                    set: { value in
                        store.setAuthoritySettings(store.authoritySettings.settingRemotePromptCompilation(value))
                    }
                ),
                remotePromptCompilationAvailable:
                    store.authoritySettings.remotePromptCompilationControlEnabled,
                showRemotePromptCompilationControl: store.selectedProviderRequiresRemoteNetwork,
                enabled: store.canComposeInActiveChat,
                skillMode: store.skillSelectionMode,
                highRiskAuthority: store.authoritySettings.isHighRisk,
                attachments: store.activeChatAttachments,
                attachmentBusy: store.nativeAttachmentBusy,
                attachmentMessage: store.nativeAttachmentMessage,
                addFiles: store.stageNativeFiles,
                removeAttachment: store.removeNativeAttachment
            ) {
                guard store.canComposeInActiveChat else { return }
                let text = draft
                store.submitPrompt(text)
                draft = ""
            }
        }
        .navigationTitle(store.activeSessionTitle)
        .onChange(of: store.activeSessionID) { _ in visibleMessageLimit = 40 }
        // Avoid animating an entire variable-height transcript when the
        // compiler changes phase; only animate local, bounded controls.
        .onAppear { seedComposerIfNeeded() }
        .onChange(of: store.composerSeed) { _ in seedComposerIfNeeded() }
        .task(id: store.pendingApproval?.requestID) {
            guard let expiresAt = store.pendingApproval?.expiresAt else { return }
            let delay = expiresAt.timeIntervalSinceNow
            if delay > 0 {
                try? await Task.sleep(for: .seconds(delay))
            }
            guard !Task.isCancelled else { return }
            store.reconcileActiveApprovalValidity()
        }
    }

    private func seedComposerIfNeeded() {
        guard draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty,
              let seed = store.takeComposerSeed() else { return }
        draft = seed
    }
}

private struct ChatContextRail: View {
    @ObservedObject var store: CAPTOperatorStore

    var body: some View {
        VStack(spacing: 0) {
            HStack(spacing: 10) {
                HStack(spacing: 8) {
                    InversionBrandMark(compact: true)
                    Text(store.provider)
                        .font(.callout.weight(.semibold))
                    Text("/")
                        .foregroundStyle(.tertiary)
                    Text(store.model)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                        .lineLimit(1)
                        .truncationMode(.middle)
                }

                Spacer(minLength: 12)

                contextChip(
                    "PI", value: store.promptIntelligence,
                    symbol: "brain.head.profile", tone: .violet
                )
                contextChip(
                    "REASON", value: reasoningLabel,
                    symbol: "dial.high", tone: .cyan
                )
                contextChip(
                    "SKILLS", value: store.skillSelectionMode.uppercased(),
                    symbol: "puzzlepiece.extension", tone: .cyan
                )
                contextChip(
                    "AUTH", value: authorityLabel,
                    symbol: "lock.shield", tone: authorityTone
                )
                contextChip(
                    "ROOT", value: rootLabel,
                    symbol: "folder", tone: .neutral
                )
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 9)

            if store.selectedProviderBlockedByNetworkAuthority {
                HStack(spacing: 8) {
                    Image(systemName: "network.slash")
                        .foregroundStyle(InversionTone.danger.color)
                    Text("Selected provider is remote, but Provider Network is Local only. Execution will fail closed until you choose a local provider or allow remote/cloud providers in Settings.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    Spacer(minLength: 0)
                }
                .padding(.horizontal, 18)
                .padding(.vertical, 7)
                .background(InversionTone.danger.color.opacity(0.07))
                .overlay(alignment: .top) { InversionDivider() }
            }
        }
        .background(Color(nsColor: .controlBackgroundColor))
    }

    private var reasoningLabel: String {
        let frozen = store.pendingApproval?.reasoningEffort
            ?? store.promptProposal?.reasoningEffort
            ?? store.reasoningEffort
        return (frozen.isEmpty ? "DEFAULT" : frozen).uppercased()
    }

    private var authorityLabel: String {
        if store.selectedProviderBlockedByNetworkAuthority { return "BLOCKED" }
        return store.authoritySettings.isHighRisk ? "ELEVATED" : "BOUNDED"
    }

    private var authorityTone: InversionTone {
        if store.selectedProviderBlockedByNetworkAuthority { return .danger }
        return store.authoritySettings.isHighRisk ? .amber : .success
    }

    private var rootLabel: String {
        let url = URL(fileURLWithPath: store.targetRoot)
        let last = url.lastPathComponent
        return last.isEmpty ? store.targetRoot : last
    }

    private func contextChip(
        _ label: String,
        value: String,
        symbol: String,
        tone: InversionTone
    ) -> some View {
        HStack(spacing: 5) {
            Image(systemName: symbol)
                .font(.caption2)
                .foregroundStyle(tone.color)
            Text(label)
                .font(.system(size: 9, weight: .semibold))
                .tracking(0.65)
                .foregroundStyle(.tertiary)
            Text(value)
                .font(.caption2.monospaced().weight(.medium))
                .lineLimit(1)
        }
        .padding(.horizontal, 8)
        .padding(.vertical, 5)
        .background(Color.primary.opacity(0.04), in: Capsule())
    }
}

private struct MessageRow: View {
    let message: CAPTChatMessage
    let artifactRoots: [URL]
    @State private var showsExecutionDetails = false
    @State private var generatedArtifact: CAPTGeneratedMediaArtifact?
    @State private var previewArtifactURL: URL?

    var body: some View {
        Group {
            if message.role == .system {
                systemMessage
            } else {
                HStack(alignment: .top) {
                if message.role == .user { Spacer(minLength: 110) }
                messageSurface
                    .frame(maxWidth: 760, alignment: message.role == .user ? .trailing : .leading)
                if message.role != .user { Spacer(minLength: 110) }
                }
            }
        }
        .quickLookPreview($previewArtifactURL)
        .task(id: message.id) {
            guard let details = message.executionDetailsJSON else { return }
            generatedArtifact = await Task.detached(priority: .utility) {
                CAPTGeneratedMediaLocator.inspect(
                    detailsJSON: details, allowedRoots: artifactRoots
                )
            }.value
        }
    }

    private var messageSurface: some View {
        HStack(alignment: .top, spacing: 0) {
            if message.role != .user {
                Rectangle()
                    .fill(roleTone.color.opacity(0.8))
                    .frame(width: 2)
            }
            VStack(alignment: .leading, spacing: 8) {
                HStack(spacing: 8) {
                    Text(roleLabel)
                        .font(.caption2.weight(.semibold))
                        .tracking(0.85)
                        .foregroundStyle(roleTone.color)
                    if let state = message.authorityState {
                        InversionStatusBadge(state, monospaced: true)
                    }
                    Spacer(minLength: 0)
                    Text(message.timestamp.formatted(date: .omitted, time: .shortened))
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.tertiary)
                }
                Text(message.text)
                    .textSelection(.enabled)
                    .font(.body)
                    .lineSpacing(2)
                if let artifact = generatedArtifact {
                    HStack(spacing: 8) {
                        Image(systemName: artifact.kind == .image ? "photo" :
                              artifact.kind == .video ? "film" : "waveform")
                        Text("Unverified generated " + artifact.kind.rawValue +
                             " · " + ByteCountFormatter.string(fromByteCount: artifact.byteCount, countStyle: .file))
                            .font(.caption)
                            .foregroundStyle(.secondary)
                        Spacer()
                        Button("Preview artifact") {
                            previewArtifactURL = URL(fileURLWithPath: artifact.path)
                        }
                        .buttonStyle(.bordered)
                        .controlSize(.small)
                    }
                    .help("Digest checked locally. Not independent result verification.")
                }
                if let details = message.executionDetailsJSON, !details.isEmpty {
                    DisclosureGroup("Execution details", isExpanded: $showsExecutionDetails) {
                        ScrollView([.vertical, .horizontal]) {
                            Text(details)
                                .font(.caption.monospaced())
                                .textSelection(.enabled)
                                .frame(maxWidth: .infinity, alignment: .leading)
                                .padding(.top, 6)
                        }
                        .frame(maxHeight: 320)
                    }
                    .font(.caption)
                    .foregroundStyle(.secondary)
                }
            }
            .padding(14)
            if message.role == .user {
                Rectangle()
                    .fill(roleTone.color.opacity(0.8))
                    .frame(width: 2)
            }
        }
        .background(Color(nsColor: .controlBackgroundColor), in: RoundedRectangle(cornerRadius: 11, style: .continuous))
        .overlay {
            RoundedRectangle(cornerRadius: 11, style: .continuous)
                .strokeBorder(roleTone.color.opacity(0.14), lineWidth: 1)
        }
    }

    private var systemMessage: some View {
        HStack(spacing: 8) {
            Image(systemName: "circle.hexagongrid")
                .foregroundStyle(InversionTone.cyan.color)
            Text(message.text)
                .font(.caption)
                .foregroundStyle(.secondary)
                .textSelection(.enabled)
        }
        .padding(.horizontal, 12)
        .padding(.vertical, 7)
        .background(Color.primary.opacity(0.035), in: Capsule())
        .frame(maxWidth: .infinity)
    }

    private var roleTone: InversionTone {
        message.role == .user ? .amber : .cyan
    }

    private var roleLabel: String {
        message.role == .user ? "OPERATOR" : "CAPT"
    }
}

private struct ChatProgressCard: View {
    let title: String
    let detail: String
    let tone: InversionTone

    var body: some View {
        InversionPanel(tone: tone) {
            HStack(alignment: .top, spacing: 12) {
                ProgressView()
                    .controlSize(.small)
                    .tint(tone.color)
                VStack(alignment: .leading, spacing: 4) {
                    Text(title).font(.headline)
                    Text(detail)
                        .font(.callout)
                        .foregroundStyle(.secondary)
                }
                Spacer()
            }
        }
        .frame(maxWidth: 760)
    }
}

private struct HumanVerificationCard: View {
    let driverRunID: String
    @Binding var note: String
    let isBusy: Bool
    let accept: () -> Void
    let reject: () -> Void

    var body: some View {
        InversionPanel(tone: .amber) {
            VStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .top) {
                    InversionSectionHeader(
                        "Human verification required",
                        eyebrow: "HUMAN VERIFICATION BOUNDARY",
                        detail: "The provider run completed, but its completion claim is still proposed. Your disposition becomes HumanAttestation evidence; verification-plane classification and ClaimGuard promotion remain separate runtime authorities.",
                        symbol: "checkmark.seal",
                        tone: .amber
                    )
                    Spacer()
                    InversionStatusBadge("AWAITING VERIFICATION", tone: .amber)
                }
                InversionDivider()
                InversionKeyValueRow("driver run", value: driverRunID, monospaced: true)
                TextField("Verification note (optional)", text: $note, axis: .vertical)
                    .lineLimit(1...4)
                    .textFieldStyle(.roundedBorder)
                Text("Accept verifies that the visible provider result satisfies the requested acceptance criteria. Reject records that it does not. Neither action reruns the model.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
                HStack {
                    Button("Reject Result", role: .destructive, action: reject)
                        .disabled(isBusy)
                    Spacer()
                    if isBusy { ProgressView().controlSize(.small) }
                    Button(action: accept) {
                        Label("Verify & Accept", systemImage: "checkmark.seal.fill")
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(isBusy)
                }
            }
        }
        .frame(maxWidth: 820)
    }
}

private struct ApprovalCard: View {
    let pending: CAPTPendingApproval
    let isBusy: Bool
    let approve: () -> Void
    let deny: () -> Void

    var body: some View {
        InversionPanel(tone: .amber) {
            VStack(alignment: .leading, spacing: 14) {
                HStack(alignment: .top) {
                    InversionSectionHeader(
                        "Execution approval required",
                        eyebrow: "HUMAN AUTHORITY BOUNDARY",
                        detail: "Review the exact execution identity before CAPT consumes this one-use approval.",
                        symbol: "person.crop.circle.badge.checkmark",
                        tone: .amber
                    )
                    InversionStatusBadge("awaiting approval", tone: .amber)
                }

                InversionDivider()

                Text(pending.objective)
                    .font(.body.weight(.medium))
                    .lineLimit(4)
                    .textSelection(.enabled)

                HStack(spacing: 8) {
                    InversionMetric("provider", value: pending.provider, symbol: "cpu", tone: .cyan)
                    InversionMetric("model", value: pending.model, symbol: "cube")
                    if !pending.skillNames.isEmpty {
                        InversionMetric(
                            "skills",
                            value: "\(pending.skillNames.count)",
                            symbol: "puzzlepiece.extension",
                            tone: .cyan
                        )
                    }
                }

                InversionKeyValueRow("request", value: pending.requestID, monospaced: true)
                InversionKeyValueRow(
                    "prompt digest",
                    value: pending.promptAssemblyDigest,
                    tone: .cyan,
                    monospaced: true
                )
                if !pending.skillNames.isEmpty {
                    InversionKeyValueRow("skills", value: pending.skillNames.joined(separator: " · "))
                }
                if let proposalID = pending.proposalID {
                    InversionKeyValueRow(
                        "proposal",
                        value: proposalID + " · " + (pending.selectedPromptKind ?? "selected"),
                        monospaced: true
                    )
                }
                if let expiresAt = pending.expiresAt {
                    InversionKeyValueRow(
                        "expires",
                        value: expiresAt.formatted(date: .omitted, time: .standard),
                        tone: .amber
                    )
                }

                HStack {
                    Button("Deny", role: .destructive, action: deny)
                        .disabled(isBusy || !pending.isActionable())
                    Spacer()
                    Button(action: approve) {
                        Label("Approve & Run", systemImage: "play.fill")
                    }
                    .buttonStyle(.borderedProminent)
                    .disabled(isBusy || !pending.isActionable())
                }
            }
        }
        .frame(maxWidth: 820)
    }
}

private struct ComposerView: View {
    @Binding var draft: String
    @Binding var promptIntelligence: String
    @Binding var developmentMode: Bool
    @Binding var cohortEnabled: Bool
    @Binding var vesselsPerCohort: Int
    @Binding var reasoningEffort: String
    @Binding var remotePromptCompilationAllowed: Bool
    let remotePromptCompilationAvailable: Bool
    let showRemotePromptCompilationControl: Bool
    let enabled: Bool
    let skillMode: String
    let highRiskAuthority: Bool
    let attachments: [CAPTNativeAttachment]
    let attachmentBusy: Bool
    let attachmentMessage: String
    let addFiles: ([URL]) -> Void
    let removeAttachment: (UUID) -> Void
    let send: () -> Void
    @State private var previewURL: URL?

    private var modes: [String] {
        developmentMode ? ["AUTO", "OFF", "OMNI", "META", "FORGE", "SIGMA"]
                        : ["AUTO", "OFF", "OMNI", "META"]
    }
    private let reasoningModes = ["", "none", "minimal", "low", "medium", "high", "xhigh"]

    var body: some View {
        VStack(spacing: 0) {
            HStack(alignment: .bottom, spacing: 10) {
                VStack(alignment: .leading, spacing: 8) {
                    HStack(spacing: 8) {
                        Image(systemName: "brain.head.profile")
                            .foregroundStyle(InversionTone.violet.color)
                        Picker("Prompt Intelligence", selection: $promptIntelligence) {
                            ForEach(modes, id: \.self) { Text($0).tag($0) }
                        }
                        .labelsHidden()
                        .pickerStyle(.menu)
                        .frame(width: 102)
                        .disabled(!enabled)

                        HStack(spacing: 5) {
                            Image(systemName: "dial.high")
                                .foregroundStyle(InversionTone.cyan.color)
                            Picker("Reasoning", selection: $reasoningEffort) {
                                ForEach(reasoningModes, id: \.self) { mode in
                                    Text(mode.isEmpty ? "DEFAULT" : mode.uppercased()).tag(mode)
                                }
                            }
                            .labelsHidden()
                            .pickerStyle(.menu)
                            .frame(width: 96)
                            .disabled(!enabled)
                        }
                        .help("Reasoning effort frozen into the proposal, HumanApproval, and provider dispatch")

                        Toggle("DEV MODE", isOn: $developmentMode)
                            .toggleStyle(.switch)
                            .tint(InversionTone.amber.color)
                            .controlSize(.mini)
                            .disabled(!enabled)
                            .help("Enable engineering-only FORGE/SIGMA analysis. General writing stays OMNI/META.")

                        if showRemotePromptCompilationControl {
                            Toggle("REMOTE PI", isOn: $remotePromptCompilationAllowed)
                                .toggleStyle(.switch)
                                .controlSize(.mini)
                                .disabled(!enabled || !remotePromptCompilationAvailable)
                                .help("Allow Prompt Intelligence to use the selected remote model")
                        }

                        Text(promptIntelligence == "AUTO"
                             ? (developmentMode ? "Engineering work may use FORGE/SIGMA; other tasks stay OMNI/META."
                                                : "General mode: OMNI/META only.")
                             : "Explicit stage mode is recorded in proposal provenance.")
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .lineLimit(1)

                        Spacer(minLength: 8)

                        InversionStatusBadge(
                            skillMode == "off" ? "skills off" : "skills " + skillMode,
                            tone: skillMode == "off" ? .neutral : .cyan
                        )
                        if highRiskAuthority {
                            InversionStatusBadge("elevated authority", tone: .amber)
                        }
                    }

                    HStack(spacing: 12) {
                        Toggle("COHORT CHARTER", isOn: $cohortEnabled)
                            .toggleStyle(.switch)
                            .controlSize(.mini)
                            .disabled(!enabled)
                            .help("Opt in to one verified deep-charter cohort for this model task. Vessels are independent analytical perspectives, not extra inference calls.")
                        if cohortEnabled {
                            Stepper(value: $vesselsPerCohort, in: 1...1000) {
                                Text("\(vesselsPerCohort) vessels")
                                    .monospacedDigit()
                            }
                            .frame(width: 150)
                            .disabled(!enabled)
                            Text("1 cohort per approval · parallel perspectives · no extra inference calls")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        } else {
                            Text("Cohorts and vessels disabled by default")
                                .font(.caption)
                                .foregroundStyle(.secondary)
                        }
                        Spacer(minLength: 0)
                    }

                    if showRemotePromptCompilationControl &&
                        promptIntelligence != "OFF" &&
                        !remotePromptCompilationAllowed {
                        Label(
                            remotePromptCompilationAvailable
                                ? "Remote Prompt Intelligence is off. Enable REMOTE PI to enhance with the selected cloud model."
                                : "Remote Prompt Intelligence is blocked because Provider Network is Local only.",
                            systemImage: "brain.head.profile"
                        )
                        .font(.caption)
                        .foregroundStyle(InversionTone.amber.color)
                    }

                    if !attachments.isEmpty {
                        ScrollView(.horizontal) {
                            HStack(spacing: 8) {
                                ForEach(attachments) { item in
                                    HStack(spacing: 6) {
                                        Image(systemName: item.kind == .image ? "photo" :
                                              item.kind == .video ? "film" :
                                              item.kind == .audio ? "waveform" : "doc")
                                        VStack(alignment: .leading, spacing: 1) {
                                            Text(item.originalName).lineLimit(1)
                                            Text(item.sizeLabel + " · " + item.kind.rawValue)
                                                .font(.caption2).foregroundStyle(.secondary)
                                        }
                                        Button("Preview") {
                                            previewURL = URL(fileURLWithPath: item.stagedPath)
                                        }
                                        .controlSize(.mini)
                                        Button {
                                            removeAttachment(item.id)
                                        } label: {
                                            Image(systemName: "xmark.circle")
                                        }
                                        .buttonStyle(.plain)
                                        .help("Discard the local attachment")
                                    }
                                    .padding(8)
                                    .background(.thinMaterial, in: RoundedRectangle(cornerRadius: 9))
                                }
                            }
                        }
                    }
                    if !attachmentMessage.isEmpty || !attachments.isEmpty {
                        Text(attachments.isEmpty
                             ? attachmentMessage
                             : "Local-only quarantine · files are not sent to models. " + attachmentMessage)
                            .font(.caption2)
                            .foregroundStyle(.orange)
                            .fixedSize(horizontal: false, vertical: true)
                    }

                    HStack(alignment: .bottom, spacing: 10) {
                        Button {
                            let picker = NSOpenPanel()
                            picker.canChooseFiles = true
                            picker.canChooseDirectories = false
                            picker.allowsMultipleSelection = true
                            picker.treatsFilePackagesAsDirectories = false
                            picker.message = "Files are copied into private local staging; not uploaded to models."
                            picker.begin { response in
                                if response == .OK { addFiles(picker.urls) }
                            }
                        } label: {
                            Label("Attach files", systemImage: "paperclip")
                                .labelStyle(.iconOnly)
                        }
                        .buttonStyle(.bordered)
                        .disabled(!enabled || attachmentBusy || attachments.count >= 16)
                        .help("Choose any regular file type for private local staging (2 GiB per file).")
                        .accessibilityIdentifier("chat-attach-files")

                        TextField("Message CAPT…", text: $draft, axis: .vertical)
                            .lineLimit(1...8)
                            .textFieldStyle(.plain)
                            .font(.body)
                            .padding(.horizontal, 12)
                            .padding(.vertical, 10)
                            .background(Color(nsColor: .textBackgroundColor), in: RoundedRectangle(cornerRadius: 10, style: .continuous))
                            .overlay {
                                RoundedRectangle(cornerRadius: 12, style: .continuous)
                                    .strokeBorder(
                                        draft.isEmpty
                                            ? Color.primary.opacity(0.08)
                                            : InversionTone.amber.color.opacity(0.26),
                                        lineWidth: 1
                                    )
                            }

                        Button(action: send) {
                            Image(systemName: "arrow.up")
                                .font(.system(size: 13, weight: .bold))
                                .frame(width: 30, height: 30)
                        }
                        .buttonStyle(.borderedProminent)
                        .keyboardShortcut(.return, modifiers: [.command])
                        .disabled(!enabled || !attachments.isEmpty ||
                                  draft.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                        .help(attachments.isEmpty ? "Send (⌘↩)" :
                              "Remove local-only attachments before sending; provider media routing is not yet admitted.")
                    }
                }
            }
            .padding(.horizontal, 18)
            .padding(.vertical, 13)
            .background(Color(nsColor: .controlBackgroundColor))
            .quickLookPreview($previewURL)
        }
    }
}
