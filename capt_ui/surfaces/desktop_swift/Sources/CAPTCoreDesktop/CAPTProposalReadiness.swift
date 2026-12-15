import Foundation

/// Council P0-2 (2026-12-12): what the operator may do with a proposal is
/// decided only by authoritative RuntimeService state for the CURRENT
/// proposal, revision and runtime connection generation. Missing, refused and
/// indeterminate are distinct and never actionable; nothing defaults to ready.
public enum CAPTProposalReadiness: Equatable, Sendable {
    case ready
    case awaitingOperator(String)      // clarification_required / awaiting_software_toggle
    case refused
    case blocked
    case unavailable                   // compiler_unavailable
    case draft                         // draft_generated
    case missing(String)               // runtime has no record, or status absent
    case indeterminate(String)         // unconfirmed, conflicting or stale evidence

    /// Only `.ready` may enable the governed upgrade.
    public var isActionable: Bool { self == .ready }

    public var label: String {
        switch self {
        case .ready: return "READY FOR APPROVAL"
        case .awaitingOperator(let s): return s.replacingOccurrences(of: "_", with: " ").uppercased()
        case .refused: return "REFUSED · NOT ACTIONABLE"
        case .blocked: return "BLOCKED · NOT ACTIONABLE"
        case .unavailable: return "COMPILER UNAVAILABLE"
        case .draft: return "DRAFT · NOT ACTIONABLE"
        case .missing: return "MISSING · NOT ACTIONABLE"
        case .indeterminate: return "INDETERMINATE · NOT ACTIONABLE"
        }
    }

    public var detail: String {
        switch self {
        case .missing(let d), .indeterminate(let d), .awaitingOperator(let d): return d
        case .refused: return "The runtime refused this compilation. Nothing can be approved from it."
        case .blocked: return "A material blocker is open. The runtime will not mark this ready."
        case .unavailable: return "The compiler produced no approvable upgrade."
        case .draft: return "A draft only; the runtime has not validated it."
        case .ready: return "The runtime reports this exact revision ready on the current connection."
        }
    }
}

/// The last authoritative confirmation the app holds for a session's proposal.
public struct CAPTProposalAuthority: Codable, Equatable, Sendable {
    public enum Verdict: String, Codable, Sendable { case confirmed, missing, indeterminate }
    public let verdict: Verdict
    public let proposalID: String
    public let revision: Int
    public let generation: String
    public let detail: String

    public init(verdict: Verdict, proposalID: String, revision: Int, generation: String, detail: String = "") {
        self.verdict = verdict
        self.proposalID = proposalID
        self.revision = revision
        self.generation = generation
        self.detail = detail
    }
}

public enum CAPTProposalReadinessResolver {
    /// Pure classification. `generation` is the app's current runtime
    /// connection generation (nil when disconnected).
    public static func classify(
        proposal: CAPTPromptProposal?,
        authority: CAPTProposalAuthority?,
        generation: String?
    ) -> CAPTProposalReadiness {
        guard let proposal else { return .missing("No proposal is recorded for this chat.") }
        if let authority, authority.proposalID == proposal.proposalID, authority.revision == proposal.revision {
            switch authority.verdict {
            case .missing: return .missing(authority.detail.isEmpty ? "The runtime has no record of this proposal." : authority.detail)
            case .indeterminate: return .indeterminate(authority.detail.isEmpty ? "Conflicting runtime evidence for this revision." : authority.detail)
            case .confirmed: break
            }
        }
        let base: CAPTProposalReadiness
        switch proposal.status {
        case "ready_for_approval": base = .ready
        case "clarification_required", "awaiting_software_toggle":
            base = .awaitingOperator(proposal.status)
        case "refused": base = .refused
        case "blocked": base = .blocked
        case "compiler_unavailable": base = .unavailable
        case "draft_generated": base = .draft
        case "unknown": return .missing("The runtime did not report a compilation status.")
        default: return .indeterminate("Unrecognised runtime status: \(proposal.status).")
        }
        guard base == .ready, proposal.isGoverned else { return base }
        // Governed Ready is actionable only when confirmed for this exact
        // proposal, revision and connection generation.
        guard let generation,
              let authority,
              authority.verdict == .confirmed,
              authority.proposalID == proposal.proposalID,
              authority.revision == proposal.revision,
              authority.generation == generation else {
            return .indeterminate("Cached status only. Waiting for the runtime to confirm this revision on the current connection.")
        }
        return .ready
    }
}
