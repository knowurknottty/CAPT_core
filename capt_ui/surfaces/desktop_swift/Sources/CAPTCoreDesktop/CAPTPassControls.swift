import Foundation

/// Operator-side view of a capt.passes/1 compiler session.
///
/// Presentation and request shaping only. RuntimeService is authoritative for
/// every transition (answers, resume, software-development toggle) and for
/// readiness. `softwareToggle` mirrors the runtime gate so the control can be
/// shown disabled with its reason; the runtime re-checks every command.
public struct CAPTPassQuestion: Codable, Equatable, Sendable, Identifiable {
    public let id: String
    public let pass: Int
    public let question: String
    public let questionDigest: String
    public let status: String

    public init(id: String, pass: Int, question: String, questionDigest: String, status: String) {
        self.id = id
        self.pass = pass
        self.question = question
        self.questionDigest = questionDigest
        self.status = status
    }

    public var isOpen: Bool { status == "open" }
}

public enum CAPTSoftwareToggleState: Equatable, Sendable {
    case available(reason: String)
    case disabled(reason: String)
    /// Normal-mode proposal: the engineering transition is not offered at all.
    case notOffered(reason: String)
    case enabled

    public var isAvailable: Bool {
        if case .available = self { return true }
        return false
    }

    public var isOffered: Bool {
        if case .notOffered = self { return false }
        return true
    }

    public var reason: String {
        switch self {
        case .available(let reason), .disabled(let reason), .notOffered(let reason): return reason
        case .enabled: return "Software development is enabled."
        }
    }
}

public struct CAPTPassSession: Codable, Equatable, Sendable {
    public static let passesPerPhase = 3
    public static let normalModeReason =
        "Not available: this proposal was started in normal mode. Engineering needs a new software-development proposal."

    public let protocolVersion: String
    public let phase: String
    public let intentPasses: Int
    public let forgePasses: Int
    public let sigmaPasses: Int
    public let softwareRequested: Bool
    public let softwareEnabled: Bool
    public let questions: [CAPTPassQuestion]
    public let answeredQuestionIDs: [String]
    public let blockers: [String]
    public let defects: [String]

    public init?(dictionary: [String: Any]?) {
        guard let session = dictionary else { return nil }
        func passes(_ key: String) -> Int {
            (session[key] as? [String: Any])?["passesCompleted"] as? Int ?? 0
        }
        let software = session["software"] as? [String: Any] ?? [:]
        protocolVersion = session["protocol"] as? String ?? ""
        phase = session["phase"] as? String ?? ""
        intentPasses = passes("intent")
        forgePasses = passes("forge")
        sigmaPasses = passes("sigma")
        softwareRequested = software["requested"] as? Bool ?? false
        softwareEnabled = software["enabled"] as? Bool ?? false
        let rawQuestions = session["questions"] as? [[String: Any]] ?? []
        questions = rawQuestions.compactMap { item in
            guard let id = item["id"] as? String, !id.isEmpty else { return nil }
            return CAPTPassQuestion(
                id: id,
                pass: item["pass"] as? Int ?? 0,
                question: item["question"] as? String ?? "",
                questionDigest: item["questionDigest"] as? String ?? "",
                status: item["status"] as? String ?? ""
            )
        }
        let answers = session["answers"] as? [[String: Any]] ?? []
        answeredQuestionIDs = answers.compactMap { $0["questionId"] as? String }
        blockers = (session["blockers"] as? [Any] ?? []).compactMap { $0 as? String }
        defects = (session["defects"] as? [Any] ?? []).compactMap { $0 as? String }
    }

    public var openQuestions: [CAPTPassQuestion] { questions.filter(\.isOpen) }

    public var softwareToggle: CAPTSoftwareToggleState {
        let total = Self.passesPerPhase
        if softwareEnabled { return .enabled }
        if !softwareRequested {
            // Captain decision 2026-12-11: a normal proposal never pivots to
            // engineering. RuntimeService refuses it as NOT_SOFTWARE_MODE.
            return .notOffered(reason: Self.normalModeReason)
        }
        if !openQuestions.isEmpty {
            return .disabled(reason: "Answer the open questions first (intent pass \(intentPasses) of \(total)).")
        }
        if phase != "intent_complete" || intentPasses != total {
            return .disabled(reason: "Available after intent pass \(total) of \(total) (now \(intentPasses) of \(total)).")
        }
        return .available(reason: "Intent passes complete. Enabling runs FORGE and SIGMA (\(total) passes each).")
    }

    /// Resume is offered only for a halted phase with nothing left to answer.
    public var canResume: Bool {
        openQuestions.isEmpty && (phase == "intent" || phase == "engineering")
    }
}

public enum CAPTPassControls {
    /// Stable per proposal revision: a resend after a lost reply is idempotent.
    public static func idempotencyKey(_ surface: String, _ action: String, _ proposal: CAPTPromptProposal) -> String {
        "\(surface)-\(action)-\(proposal.proposalID)-r\(proposal.revision)"
    }

    /// Answers keyed by the exact question id the operator answered. IDs are
    /// sent as given (case-sensitive); the runtime validates them, checks
    /// completeness and the question digest bound here.
    public static func answerPayload(
        _ proposal: CAPTPromptProposal,
        answers: [String: String]
    ) -> [String: Any] {
        let open = Dictionary(
            uniqueKeysWithValues: (proposal.passSession?.openQuestions ?? []).map { ($0.id, $0) }
        )
        let entries: [[String: Any]] = answers.keys.sorted().map { id in
            var entry: [String: Any] = [
                "questionId": id,
                "answer": answers[id, default: ""].trimmingCharacters(in: .whitespacesAndNewlines),
            ]
            if let question = open[id] { entry["questionDigest"] = question.questionDigest }
            return entry
        }
        return [
            "proposalId": proposal.proposalID,
            "proposalRevision": proposal.revision,
            "answers": entries,
        ]
    }

    /// Local completeness check for enabling the submit control only. The
    /// runtime is the authority and rejects incomplete or unknown answers.
    public static func allOpenQuestionsAnswered(
        _ proposal: CAPTPromptProposal,
        answers: [String: String]
    ) -> Bool {
        let open = proposal.passSession?.openQuestions ?? []
        return !open.isEmpty && open.allSatisfy {
            !(answers[$0.id] ?? "").trimmingCharacters(in: .whitespacesAndNewlines).isEmpty
        }
    }
}
