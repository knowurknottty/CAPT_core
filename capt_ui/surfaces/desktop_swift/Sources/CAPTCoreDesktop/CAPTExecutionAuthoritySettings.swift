import Foundation

public enum CAPTFilesystemScopeMode: String, Codable, CaseIterable, Sendable {
    case project
    case custom
    case full
}

public enum CAPTProviderNetworkPolicy: String, Codable, CaseIterable, Sendable {
    case localOnly = "local_only"
    case remoteAllowed = "remote_allowed"
}

public struct CAPTExecutionAuthoritySettings: Codable, Equatable, Sendable {
    public var filesystemScope: CAPTFilesystemScopeMode
    public var customFilesystemRoot: String
    public var fileMutationAllowed: Bool
    public var shellAccessAllowed: Bool
    public var providerNetwork: CAPTProviderNetworkPolicy
    public var remotePromptCompilationAllowed: Bool

    public init(
        filesystemScope: CAPTFilesystemScopeMode,
        customFilesystemRoot: String,
        fileMutationAllowed: Bool,
        shellAccessAllowed: Bool,
        providerNetwork: CAPTProviderNetworkPolicy,
        remotePromptCompilationAllowed: Bool
    ) {
        self.filesystemScope = filesystemScope
        self.customFilesystemRoot = customFilesystemRoot
        self.fileMutationAllowed = fileMutationAllowed
        self.shellAccessAllowed = shellAccessAllowed
        self.providerNetwork = providerNetwork
        self.remotePromptCompilationAllowed = remotePromptCompilationAllowed
    }

    public static let `default` = CAPTExecutionAuthoritySettings(
        filesystemScope: .project,
        customFilesystemRoot: "",
        fileMutationAllowed: false,
        shellAccessAllowed: false,
        providerNetwork: .localOnly,
        remotePromptCompilationAllowed: false
    )

    /// OpenRouter has no local-only transport. The selected provider must be
    /// shown to the operator as remote before HumanApproval is requested.
    /// This does not change filesystem, shell, or write authority.
    public func effectiveProviderNetwork(for provider: String) -> CAPTProviderNetworkPolicy {
        provider.trimmingCharacters(in: .whitespacesAndNewlines).lowercased() == "openrouter"
            ? .remoteAllowed : providerNetwork
    }

    /// Saved network permission and compiler opt-in, kept consistent: a saved
    /// Local-only permission always clears the remote compiler opt-in, so the
    /// opt-in can never come back silently when the network is widened later.
    public var normalized: CAPTExecutionAuthoritySettings {
        var copy = self
        if copy.providerNetwork == .localOnly {
            copy.remotePromptCompilationAllowed = false
        }
        return copy
    }

    /// Remote Prompt Intelligence compilation needs BOTH the operator's saved
    /// network permission and the explicit compiler opt-in. This reads the saved
    /// permission, never the OpenRouter execution-route override.
    public var remoteCompilationAuthorized: Bool {
        providerNetwork == .remoteAllowed && remotePromptCompilationAllowed
    }

    /// The compiler opt-in control is usable only under a saved remote permission.
    public var remotePromptCompilationControlEnabled: Bool {
        providerNetwork == .remoteAllowed
    }

    /// The picker writes the saved permission for every provider (OpenRouter
    /// included). Choosing Local-only clears the compiler opt-in.
    public func choosingProviderNetwork(_ next: CAPTProviderNetworkPolicy) -> CAPTExecutionAuthoritySettings {
        var copy = self
        copy.providerNetwork = next
        return copy.normalized
    }

    /// Turning the compiler opt-in on is refused while the saved permission is
    /// Local-only; turning it off is always allowed.
    public func settingRemotePromptCompilation(_ on: Bool) -> CAPTExecutionAuthoritySettings {
        var copy = self
        copy.remotePromptCompilationAllowed = on && providerNetwork == .remoteAllowed
        return copy
    }

    public func effectiveFilesystemRoot(projectRoot: String) -> String? {
        switch filesystemScope {
        case .project:
            let root = projectRoot.trimmingCharacters(in: .whitespacesAndNewlines)
            return root.isEmpty ? nil : root
        case .custom:
            let root = customFilesystemRoot.trimmingCharacters(in: .whitespacesAndNewlines)
            return root.isEmpty ? nil : root
        case .full:
            return "/"
        }
    }

    public var isHighRisk: Bool {
        filesystemScope == .full ||
            fileMutationAllowed ||
            shellAccessAllowed ||
            providerNetwork == .remoteAllowed
    }
}
