import SwiftUI
import AppKit
import CAPTCoreDesktop

struct PromptProposalCard: View {
    let proposal: CAPTPromptProposal
    let isBusy: Bool
    let select: (CAPTPromptSelection, String) -> Void
    let cancel: () -> Void
    // capt.passes/1 controls. Each one sends a RuntimeService command; the
    // card only shows what the runtime persisted.
    var passBusy: Bool = false
    var passMessage: String? = nil
    var answer: ([String: String]) -> Void = { _ in }
    var resume: () -> Void = {}
    var enableSoftware: () -> Void = {}
    /// Council P0-2: authoritative readiness for this revision on the current
    /// runtime connection. Governed upgrade/edit require `.ready`.
    var readiness: CAPTProposalReadiness? = nil

    private var governedActionable: Bool {
        guard proposal.isGoverned else { return true }
        return readiness?.isActionable ?? false
    }

    @State private var editing = false
    @State private var editedPrompt = ""
    @State private var showPromptDetails = true
    @State private var showVerification = true
    @State private var showConsiderations = true
    @State private var answers: [String: String] = [:]

    private var canSelect: Bool {
        proposal.isActive && proposal.isApprovalSelectable && !isBusy
    }

    private var statusLabel: String {
        if proposal.isGoverned {
            // Governed: missing, refused, blocked and indeterminate are
            // labelled distinctly; only confirmed Ready reads as ready.
            return readiness?.label ?? "INDETERMINATE · NOT ACTIONABLE"
        }
        if proposal.status == "clarification_required" && proposal.isApprovalSelectable {
            return "READY FOR APPROVAL"
        }
        return proposal.status.replacingOccurrences(of: "_", with: " ").uppercased()
    }

    private var statusTone: InversionTone {
        if proposal.isGoverned && !governedActionable { return .warning }
        if !proposal.isApprovalSelectable { return .warning }
        return .neutral
    }

    private var compilerLabel: String {
        let enabled = proposal.stageRecords.first(where: { $0.executionEnabled })
        guard let enabled else {
            return proposal.status == "compiler_unavailable"
                ? "unavailable · no completed upgrade" : "deterministic · no model stage"
        }
        let location = (enabled.endpointClass ?? "unknown").lowercased()
        let provider = enabled.provider ?? "unknown-provider"
        let model = enabled.model ?? "unknown-model"
        return "\(location) · \(provider) · \(model)"
    }

    private var executedStageCount: Int {
        proposal.stageRecords.filter(\.executionEnabled).count
    }

    var body: some View {
        InversionPanel(tone: statusTone) {
            VStack(alignment: .leading, spacing: 14) {
                header
                stagePipeline
                if let pass = proposal.passSession { passSection(pass) }
                if showPromptDetails { promptComparison }
                verificationSection
                if editing { editSection }
                actionBoundary
            }
        }
        .task(id: proposal.proposalID) { editedPrompt = proposal.proposedPrompt }
        .onChange(of: proposal.revision) { _ in answers = [:] }
    }

    private var header: some View {
        VStack(alignment: .leading, spacing: 12) {
            HStack(alignment: .top, spacing: 12) {
                InversionSectionHeader(
                    proposal.status == "compiler_unavailable" ? "Compilation unavailable"
                        : (proposal.isGoverned && !governedActionable) ? "Not actionable · " + (readiness?.label ?? "INDETERMINATE").capitalized
                        : (proposal.hasMaterialUpgrade ? "Enhanced proposal ready" : "Prompt Intelligence proposal"),
                    eyebrow: "PRE-EXECUTION · GOVERNED REVIEW",
                    detail: proposal.status == "compiler_unavailable"
                        ? "Prompt enhancement did not produce an approvable upgrade. The original request was preserved; earlier transport attempts may have incurred usage. Use the original, or cancel and retry after repairing the compiler."
                        : "Review the Prompt Intelligence result before choosing the exact prompt bytes for HumanApproval. No execution authority has been consumed.",
                    symbol: "brain.head.profile",
                    tone: statusTone
                )
                Spacer(minLength: 8)
                InversionStatusBadge(statusLabel, tone: statusTone)
            }

            HStack(spacing: 10) {
                InversionMetric("revision", value: "r\(proposal.revision)", symbol: "arrow.triangle.2.circlepath", tone: .violet)
                InversionMetric("stages run", value: "\(executedStageCount)", symbol: "point.3.connected.trianglepath.dotted", tone: .cyan)
                InversionMetric("verification", value: "\(proposal.verificationCriteria.count)", symbol: "checkmark.seal", tone: .success)
                InversionMetric("questions", value: "\(proposal.unresolvedQuestions.count)", symbol: "questionmark.circle", tone: proposal.unresolvedQuestions.isEmpty ? .neutral : .amber)
                Spacer(minLength: 0)
            }

            InversionKeyValueRow("compiler", value: compilerLabel, tone: .cyan, monospaced: true)
            InversionKeyValueRow("proposal", value: proposal.proposalID, monospaced: true)
            if proposal.status == "compiler_unavailable" {
                Label("No upgrade was retained. Use Original or cancel and retry after fixing the configured compiler.", systemImage: "exclamationmark.triangle")
                    .font(.caption.weight(.medium))
                    .foregroundStyle(.orange)
                    .accessibilityIdentifier("pi-compiler-unavailable")
            }
            if !proposal.rationale.isEmpty {
                Text(proposal.rationale)
                    .font(.caption)
                    .foregroundStyle(.secondary)
                    .fixedSize(horizontal: false, vertical: true)
            }
        }
    }

    private var stagePipeline: some View {
        VStack(alignment: .leading, spacing: 8) {
            Text("PROMPT PIPELINE")
                .font(.caption2.weight(.semibold))
                .tracking(1.0)
                .foregroundStyle(.secondary)

            if proposal.stageChain.isEmpty {
                HStack(spacing: 8) {
                    InversionStatusBadge("ENHANCEMENT OFF", tone: .neutral)
                    Text("Literal operator prompt is the proposal basis.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                }
            } else {
                ScrollView(.horizontal, showsIndicators: false) {
                    HStack(spacing: 6) {
                        ForEach(Array(proposal.stageChain.enumerated()), id: \.offset) { index, stage in
                            stageNode(stage)
                            if index < proposal.stageChain.count - 1 {
                                Image(systemName: "chevron.right")
                                    .font(.caption2.weight(.semibold))
                                    .foregroundStyle(.tertiary)
                            }
                        }
                    }
                }
            }
        }
    }

    private func stageNode(_ stage: String) -> some View {
        let record = proposal.stageRecords.first { $0.stage.caseInsensitiveCompare(stage) == .orderedSame }
        let executed = record?.executionEnabled ?? false
        return HStack(spacing: 6) {
            Circle()
                .fill(executed ? InversionTone.cyan.color : Color.secondary.opacity(0.45))
                .frame(width: 6, height: 6)
            Text(stage.uppercased())
                .font(.caption2.monospaced().weight(.semibold))
            if executed {
                Text("RUN")
                    .font(.system(size: 8, weight: .bold, design: .monospaced))
                    .foregroundStyle(InversionTone.cyan.color)
            }
        }
        .padding(.horizontal, 9)
        .padding(.vertical, 6)
        .background((executed ? InversionTone.cyan.color : Color.primary).opacity(executed ? 0.09 : 0.035), in: Capsule())
        .overlay {
            Capsule().strokeBorder((executed ? InversionTone.cyan.color : Color.primary).opacity(executed ? 0.22 : 0.08), lineWidth: 1)
        }
        .help(record?.rationale.isEmpty == false ? record!.rationale : (executed ? "Executed prompt stage" : "Stage present but not executed"))
    }

    private var actionBoundary: some View {
        VStack(alignment: .leading, spacing: 10) {
            InversionDivider()
            HStack(spacing: 8) {
                Label("PROMPT SELECTION · HUMAN APPROVAL FOLLOWS", systemImage: "signature")
                    .font(.caption2.weight(.semibold))
                    .tracking(0.9)
                    .foregroundStyle(statusTone.color)
                Spacer()
                Button(showPromptDetails ? "Hide Comparison" : "Compare Prompts") {
                    withAnimation(.easeInOut(duration: 0.18)) { showPromptDetails.toggle() }
                }
                .controlSize(.small)
            }

            HStack {
                Button("Cancel Proposal", role: .destructive, action: cancel)
                    .disabled(isBusy)
                Spacer()
                Button(editing ? "Close Editor" : "Edit Upgrade") {
                    withAnimation(.easeInOut(duration: 0.18)) { editing.toggle() }
                }
                .disabled(!canSelect)
                Button("Use Original") { select(.original, "") }
                    .disabled(!canSelect)
                if editing {
                    Button("Use Edited") { select(.edited, editedPrompt) }
                        .disabled(!canSelect || !governedActionable || editedPrompt.trimmingCharacters(in: .whitespacesAndNewlines).isEmpty)
                }
                Button {
                    select(.upgrade, "")
                } label: {
                    Label("Use Enhanced Prompt", systemImage: "arrow.right")
                }
                .buttonStyle(.borderedProminent)
                .disabled(!canSelect || !proposal.hasMaterialUpgrade || !proposal.isUpgradeEligible || !governedActionable)
                .help(proposal.isUpgradeEligible && governedActionable ? "Bind the enhanced prompt into HumanApproval"
                      : "Not actionable: " + (readiness?.detail ?? "runtime status \(proposal.status)"))
            }
        }
    }

    private var editSection: some View {
        InversionPanel(tone: .amber, padding: 13) {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text("OPERATOR-EDITED BASIS")
                        .font(.caption2.weight(.semibold))
                        .tracking(1.0)
                        .foregroundStyle(InversionTone.amber.color)
                    Spacer()
                    Text("exact bytes")
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
                TextEditor(text: $editedPrompt)
                    .font(.body.monospaced())
                    .frame(minHeight: 140)
                    .padding(7)
                    .background(Color.primary.opacity(0.035), in: RoundedRectangle(cornerRadius: 9))
                    .overlay {
                        RoundedRectangle(cornerRadius: 9)
                            .strokeBorder(Color.primary.opacity(0.10), lineWidth: 1)
                    }
                Text("If selected, these edited bytes—not the displayed upgrade—become the exact prompt bound into HumanApproval.")
                    .font(.caption)
                    .foregroundStyle(.secondary)
            }
        }
    }

    private var promptComparison: some View {
        VStack(alignment: .leading, spacing: 10) {
            Text("PROMPT COMPARISON")
                .font(.caption2.weight(.semibold))
                .tracking(1.0)
                .foregroundStyle(.secondary)

            HStack(alignment: .top, spacing: 10) {
                promptPane(
                    label: "ORIGINAL",
                    digest: proposal.originalPromptDigest,
                    text: proposal.originalPrompt,
                    tone: .neutral
                )
                promptPane(
                    label: "CAPT UPGRADE",
                    digest: proposal.proposedPromptDigest,
                    text: proposal.proposedPrompt,
                    tone: .violet
                )
            }
        }
    }

    private func promptPane(label: String, digest: String, text: String, tone: InversionTone) -> some View {
        InversionPanel(tone: tone, padding: 12) {
            VStack(alignment: .leading, spacing: 8) {
                HStack {
                    Text(label)
                        .font(.caption2.weight(.semibold))
                        .tracking(0.9)
                        .foregroundStyle(tone == .neutral ? Color.secondary : tone.color)
                    Spacer()
                    Text(shortDigest(digest))
                        .font(.caption2.monospaced())
                        .foregroundStyle(.tertiary)
                }
                ScrollView {
                    Text(text)
                        .font(.callout)
                        .frame(maxWidth: .infinity, alignment: .topLeading)
                        .textSelection(.enabled)
                }
                .frame(minHeight: 145, maxHeight: 280)
                HStack {
                    Text("\(text.count) characters")
                        .font(.caption2.monospacedDigit())
                        .foregroundStyle(.secondary)
                    Spacer()
                    Button {
                        NSPasteboard.general.clearContents()
                        NSPasteboard.general.setString(text, forType: .string)
                    } label: {
                        Label("Copy prompt", systemImage: "doc.on.doc")
                    }
                    .buttonStyle(.plain)
                    .controlSize(.small)
                }
            }
        }
        .frame(maxWidth: .infinity)
    }

    @ViewBuilder
    private var verificationSection: some View {
        if !proposal.verificationCriteria.isEmpty || !proposal.unresolvedQuestions.isEmpty {
            VStack(spacing: 8) {
                if !proposal.verificationCriteria.isEmpty {
                    DisclosureGroup(
                        isExpanded: $showVerification,
                        content: {
                            VStack(alignment: .leading, spacing: 7) {
                                ForEach(proposal.verificationCriteria, id: \.self) { item in
                                    HStack(alignment: .top, spacing: 8) {
                                        Image(systemName: "checkmark.circle")
                                            .foregroundStyle(InversionTone.success.color)
                                        Text(item)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }
                            }
                            .padding(.top, 8)
                        },
                        label: {
                            HStack {
                                Text("VERIFICATION CONTRACT")
                                    .font(.caption2.weight(.semibold))
                                    .tracking(0.9)
                                Spacer()
                                InversionStatusBadge("\(proposal.verificationCriteria.count)", tone: .success, monospaced: true)
                            }
                        }
                    )
                }

                if !proposal.unresolvedQuestions.isEmpty {
                    let blocking = !proposal.isApprovalSelectable
                    DisclosureGroup(
                        isExpanded: $showConsiderations,
                        content: {
                            VStack(alignment: .leading, spacing: 7) {
                                ForEach(proposal.unresolvedQuestions, id: \.self) { item in
                                    HStack(alignment: .top, spacing: 8) {
                                        Image(systemName: blocking ? "exclamationmark.circle" : "questionmark.circle")
                                            .foregroundStyle(blocking ? InversionTone.warning.color : InversionTone.amber.color)
                                        Text(item)
                                            .font(.caption)
                                            .foregroundStyle(.secondary)
                                    }
                                }
                            }
                            .padding(.top, 8)
                        },
                        label: {
                            HStack {
                                Text(blocking ? "BLOCKING CLARIFICATIONS" : "ADVISORY CONSIDERATIONS")
                                    .font(.caption2.weight(.semibold))
                                    .tracking(0.9)
                                Spacer()
                                InversionStatusBadge(
                                    "\(proposal.unresolvedQuestions.count)",
                                    tone: blocking ? .warning : .amber,
                                    monospaced: true
                                )
                            }
                        }
                    )
                }
            }
        }
    }

    // MARK: capt.passes/1

    private func passSection(_ pass: CAPTPassSession) -> some View {
        let total = CAPTPassSession.passesPerPhase
        let toggle = pass.softwareToggle
        let open = pass.openQuestions
        let canAnswer = !passBusy && !isBusy && proposal.isActive &&
            CAPTPassControls.allOpenQuestionsAnswered(proposal, answers: answers)
        return InversionPanel(tone: open.isEmpty ? .cyan : .amber, padding: 13) {
            VStack(alignment: .leading, spacing: 10) {
                HStack {
                    Text("REFINEMENT PASSES · \(pass.protocolVersion)")
                        .font(.caption2.weight(.semibold))
                        .tracking(1.0)
                        .foregroundStyle(.secondary)
                    Spacer()
                    Text("phase: " + pass.phase)
                        .font(.caption2.monospaced())
                        .foregroundStyle(.secondary)
                }
                HStack(spacing: 10) {
                    InversionMetric("intent", value: "\(pass.intentPasses)/\(total)", symbol: "text.magnifyingglass", tone: .violet)
                    InversionMetric("FORGE", value: "\(pass.forgePasses)/\(total)", symbol: "hammer", tone: .cyan)
                    InversionMetric("SIGMA", value: "\(pass.sigmaPasses)/\(total)", symbol: "doc.text.magnifyingglass", tone: .cyan)
                    Spacer(minLength: 0)
                }
                .accessibilityIdentifier("pi-pass-counts")

                if !open.isEmpty {
                    Text("Only you can answer these. Your answers are saved with your identity before any further inference. Resume Compilation continues the saved pass.")
                        .font(.caption)
                        .foregroundStyle(.secondary)
                    ForEach(open) { question in
                        VStack(alignment: .leading, spacing: 5) {
                            HStack(alignment: .top, spacing: 8) {
                                Text(question.id)
                                    .font(.caption.monospaced().weight(.semibold))
                                    .padding(.horizontal, 6)
                                    .padding(.vertical, 2)
                                    .background(InversionTone.amber.color.opacity(0.15), in: Capsule())
                                    .textSelection(.enabled)
                                    .accessibilityIdentifier("pi-question-id-" + question.id)
                                Text(question.question)
                                    .font(.callout)
                                    .fixedSize(horizontal: false, vertical: true)
                                    .textSelection(.enabled)
                            }
                            TextField("Answer " + question.id, text: Binding(
                                get: { answers[question.id] ?? "" },
                                set: { answers[question.id] = $0 }
                            ))
                            .textFieldStyle(.roundedBorder)
                            .disabled(passBusy || isBusy)
                            .accessibilityIdentifier("pi-answer-" + question.id)
                        }
                    }
                    HStack {
                        Spacer()
                        Button("Save Answers") {
                            answer(answers.filter { key, _ in open.contains { $0.id == key } })
                        }
                        .buttonStyle(.borderedProminent)
                        .disabled(!canAnswer)
                        .accessibilityIdentifier("pi-submit-answers")
                    }
                }

                ForEach(pass.blockers, id: \.self) { item in
                    Label(item, systemImage: "hand.raised")
                        .font(.caption)
                        .foregroundStyle(InversionTone.warning.color)
                }

                InversionDivider()
                HStack(alignment: .center, spacing: 10) {
                    VStack(alignment: .leading, spacing: 3) {
                        Text("SOFTWARE DEVELOPMENT")
                            .font(.caption2.weight(.semibold))
                            .tracking(0.9)
                        Text(toggle.reason)
                            .font(.caption)
                            .foregroundStyle(.secondary)
                            .fixedSize(horizontal: false, vertical: true)
                            .accessibilityIdentifier("pi-software-reason")
                    }
                    Spacer()
                    if pass.canResume {
                        Button("Resume Compilation", action: resume)
                            .disabled(passBusy || isBusy || !proposal.isActive)
                            .accessibilityIdentifier("pi-resume")
                    }
                    if toggle.isOffered {
                        Button(pass.softwareEnabled ? "Software Development Enabled" : "Enable Software Development",
                               action: enableSoftware)
                            .disabled(!toggle.isAvailable || passBusy || isBusy || !proposal.isActive)
                            .help(toggle.reason)
                            .accessibilityIdentifier("pi-software-toggle")
                    }
                }
                if passBusy {
                    ProgressView().controlSize(.small)
                }
                if let passMessage {
                    Text(passMessage)
                        .font(.caption)
                        .foregroundStyle(.secondary)
                        .accessibilityIdentifier("pi-pass-message")
                }
            }
        }
    }

    private func shortDigest(_ digest: String) -> String {
        if digest.count <= 18 { return digest }
        return String(digest.prefix(11)) + "…" + String(digest.suffix(6))
    }
}
