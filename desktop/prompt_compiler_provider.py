"""Prompt Intelligence compiler transport selection for desktop runtime.

Prompt enhancement and chat execution are independent axes. A configured remote
compiler may enhance a prompt before a different provider/model executes it.
"""
from __future__ import annotations

import json
import http.client
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Optional

from capt_runtime.errors import AuthorityViolation
from capt_runtime.provider_endpoint import endpoint_class
from capt_runtime.reasoning import openai_reasoning_fields
from capt_runtime.resource_governor import TokenCostGovernor
from capt_ui.operator.secrets import resolve as resolve_secret
from capt_runtime import http_client

# Discovery and completion have different payload shapes. A completion
# may include reasoning and JSON-escaped structured output in addition to
# the requested answer. Use the common CAPT HTTP envelope bound rather
# than the legacy 256 KiB discovery ceiling.
_MAX_MODEL_DISCOVERY_BYTES = 262_144
_DEFAULT_COMPILER_MAX_OUTPUT_TOKENS = 32_768
# TokenCostGovernor's session count is CUMULATIVE over the sequential
# OMNI/META/FORGE/SIGMA stages, not the provider's per-request context window.
# A 128K session cap wrongly rejects the later stages of an otherwise valid run.
_COMPILER_SESSION_TOKEN_CAP = 1_000_000
# Conservative fallback per-stage bound (token estimates, not model metadata):
# 98K estimated input + up to 32K requested output <= 128K. This is separate
# from the cumulative budget and still fails closed before any network call.
_COMPILER_MAX_ESTIMATED_INPUT_TOKENS = 98_304


@dataclass(frozen=True)
class PromptCompilerSelection:
    provider_id: str
    model: str
    base_url: str
    endpoint_class: str = "local"
    key_ref: str = ""
    remote_authorized: bool = False
    reasoning_effort: str = ""


# Backward-compatible name used by the existing local transport tests.
LocalPromptCompilerSelection = PromptCompilerSelection


def _load_providers(ui: Path) -> list[Any]:
    try:
        doc = json.loads((ui / "providers.json").read_text())
    except (OSError, ValueError, TypeError):
        return []
    providers = doc.get("providers") if isinstance(doc, dict) else None
    return providers if isinstance(providers, list) else []


def _selection(
    providers: list[Any], provider_id: str, model: str, *, remote_authorized: bool = False, reasoning_effort: str = ""
) -> Optional[PromptCompilerSelection]:
    if not provider_id or not model:
        return None
    for provider in providers:
        if not isinstance(provider, dict) or str(provider.get("id")) != provider_id:
            continue
        transport = str(provider.get("transport") or "")
        if not provider.get("enabled", True) or transport not in {"openai_compatible", "ollama"}:
            return None
        base_url = str(provider.get("base_url") or "").rstrip("/")
        eclass = endpoint_class(base_url)
        kind = str(provider.get("kind") or "")
        models = provider.get("models")
        if isinstance(models, list) and models and model not in [str(item) for item in models]:
            return None
        if eclass == "local" and kind in {"local", "hybrid"}:
            return PromptCompilerSelection(provider_id, model, base_url, "local", str(provider.get("key_ref") or ""), False, reasoning_effort)
        if kind == "cloud" and eclass == "cloud" and remote_authorized:
            return PromptCompilerSelection(provider_id, model, base_url, "remote", str(provider.get("key_ref") or ""), True, reasoning_effort)
        return None
    return None


def _local_fallback(ui: Path, providers: list[Any]) -> Optional[PromptCompilerSelection]:
    try:
        models_doc = json.loads((ui / "models.json").read_text())
    except (OSError, ValueError, TypeError):
        models_doc = {}
    default = models_doc.get("default") if isinstance(models_doc, dict) else None
    if isinstance(default, dict):
        legacy = _selection(
            providers, str(default.get("provider") or ""), str(default.get("model") or "")
        )
        if legacy is not None and legacy.endpoint_class == "local":
            return legacy

    candidates: list[PromptCompilerSelection] = []
    for provider in providers:
        if not isinstance(provider, dict) or str(provider.get("kind")) not in {"local", "hybrid"}:
            continue
        models = provider.get("models")
        if not isinstance(models, list):
            continue
        model_ids = [str(item) for item in models if isinstance(item, str) and item.strip()]
        if not model_ids:
            continue
        preferred = next((item for item in model_ids if not item.startswith("/")), model_ids[0])
        candidate = _selection(providers, str(provider.get("id") or ""), preferred)
        if candidate is not None:
            candidates.append(candidate)
    return candidates[0] if len(candidates) == 1 else None


def select_local_prompt_compiler(ui_config_dir: Path) -> Optional[PromptCompilerSelection]:
    """Resolve only a local loopback Prompt Intelligence compiler."""
    ui = Path(ui_config_dir)
    providers = _load_providers(ui)
    if not providers:
        return None
    explicit_path = ui / "prompt-compiler.json"
    if explicit_path.exists():
        try:
            explicit = json.loads(explicit_path.read_text())
        except (OSError, ValueError, TypeError):
            return None
        if not isinstance(explicit, dict):
            return None
        prefs = explicit.get("preferences")
        if isinstance(prefs, list):
            for pref in prefs:
                if not isinstance(pref, dict):
                    continue
                candidate = _selection(
                    providers, str(pref.get("provider") or ""), str(pref.get("model") or "")
                )
                if candidate is not None and candidate.endpoint_class == "local":
                    return candidate
            return None
        candidate = _selection(
            providers, str(explicit.get("provider") or ""), str(explicit.get("model") or "")
        )
        return candidate if candidate is not None and candidate.endpoint_class == "local" else None
    return _local_fallback(ui, providers)


def select_prompt_compiler_preferences(ui_config_dir: Path) -> list[PromptCompilerSelection]:
    """Resolve all configured Prompt Intelligence preferences in declared order."""
    ui = Path(ui_config_dir)
    providers = _load_providers(ui)
    if not providers:
        return []
    explicit_path = ui / "prompt-compiler.json"
    if explicit_path.exists():
        try:
            explicit = json.loads(explicit_path.read_text())
        except (OSError, ValueError, TypeError):
            return []
        if not isinstance(explicit, dict):
            return []
        remote_authorized = bool(explicit.get("remoteCompilationAuthorized", False))
        prefs = explicit.get("preferences")
        if isinstance(prefs, list):
            resolved: list[PromptCompilerSelection] = []
            seen: set[tuple[str, str, str]] = set()
            for pref in prefs:
                if not isinstance(pref, dict):
                    continue
                candidate = _selection(
                    providers,
                    str(pref.get("provider") or ""),
                    str(pref.get("model") or ""),
                    remote_authorized=remote_authorized,
                    reasoning_effort=str(pref.get("reasoningEffort") or ""),
                )
                if candidate is None:
                    continue
                key = (candidate.provider_id, candidate.model, candidate.base_url)
                if key not in seen:
                    resolved.append(candidate)
                    seen.add(key)
            if resolved:
                return resolved
        else:
            candidate = _selection(
                providers,
                str(explicit.get("provider") or ""),
                str(explicit.get("model") or ""),
                remote_authorized=remote_authorized,
                reasoning_effort=str(explicit.get("reasoningEffort") or ""),
            )
            if candidate is not None:
                return [candidate]
    fallback = _local_fallback(ui, providers)
    return [fallback] if fallback is not None else []


def select_prompt_compiler(ui_config_dir: Path) -> Optional[PromptCompilerSelection]:
    """Resolve the first configured Prompt Intelligence preference."""
    preferences = select_prompt_compiler_preferences(ui_config_dir)
    return preferences[0] if preferences else None


class OpenAICompatiblePromptCompilerTransport:
    """Bounded JSON-schema transport for local or explicitly authorized remote compiler."""

    def __init__(
        self,
        selection: PromptCompilerSelection,
        *,
        api_key: str = "",
        timeout_seconds: int | None = None,
        max_output_tokens: int = _DEFAULT_COMPILER_MAX_OUTPUT_TOKENS,
    ):
        actual = endpoint_class(selection.base_url)
        if selection.endpoint_class == "local" and actual != "local":
            raise ValueError("local prompt compiler transport requires a loopback endpoint")
        if selection.endpoint_class == "remote" and actual != "cloud":
            raise ValueError("remote prompt compiler transport requires a remote endpoint")
        if selection.endpoint_class == "remote" and not selection.remote_authorized:
            raise ValueError("remote prompt compiler is not authorized")
        if selection.endpoint_class == "remote" and not api_key:
            raise ValueError("remote prompt compiler credential unavailable")
        self.selection = selection
        self.api_key = api_key
        # Local compiler inference on large prompts can legitimately exceed a
        # cloud-style 120 s response window. Keep the transport bounded, but
        # select the ceiling from the endpoint class rather than applying one
        # timeout to unlike execution environments.
        default_timeout = 600 if selection.endpoint_class == "local" else 120
        self.timeout_seconds = int(default_timeout if timeout_seconds is None else timeout_seconds)
        if self.timeout_seconds <= 0:
            raise ValueError("prompt compiler timeout must be positive")
        self.max_output_tokens = int(max_output_tokens)
        if self.max_output_tokens <= 0:
            raise ValueError("prompt compiler output token limit must be positive")
        self._resolved_model: Optional[str] = None
        self.last_usage: Optional[dict] = None

    @staticmethod
    def _normalized_model_id(value: str) -> str:
        return "".join(ch.lower() for ch in value if ch.isalnum())

    def _request_model(self) -> str:
        if self.selection.endpoint_class == "remote":
            return self.selection.model
        if self._resolved_model is not None:
            return self._resolved_model
        request = urllib.request.Request(
            self.selection.base_url + "/models",
            headers={"Accept": "application/json"},
            method="GET",
        )
        try:
            with http_client.open_url(request, timeout=min(self.timeout_seconds, 5)) as response:
                raw = response.read(_MAX_MODEL_DISCOVERY_BYTES + 1)
        except urllib.error.HTTPError:
            # Endpoint is reachable but may not implement model discovery.
            return self.selection.model
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            raise OSError("prompt compiler endpoint unavailable") from exc
        if len(raw) > _MAX_MODEL_DISCOVERY_BYTES:
            raise ValueError("prompt compiler model discovery exceeded byte limit")
        try:
            envelope = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError, TypeError):
            return self.selection.model
        data = envelope.get("data") if isinstance(envelope, dict) else None
        if not isinstance(data, list):
            return self.selection.model
        advertised = [
            str(item.get("id")) for item in data
            if isinstance(item, dict) and isinstance(item.get("id"), str) and item.get("id")
        ]
        if self.selection.model in advertised:
            self._resolved_model = self.selection.model
            return self._resolved_model
        needle = self._normalized_model_id(self.selection.model)
        matches = [
            model_id for model_id in advertised
            if not model_id.startswith("/") and needle and needle in self._normalized_model_id(model_id)
        ]
        if len(matches) == 1:
            self._resolved_model = matches[0]
            return self._resolved_model
        if len(matches) > 1:
            raise ValueError("prompt compiler model alias matched multiple advertised models")
        raise ValueError("configured prompt compiler model is not advertised by local endpoint")

    def __call__(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        # Never attribute the previous request's usage to a failed request.
        self.last_usage = None
        response_schema = payload.get("responseSchema")
        if not isinstance(response_schema, Mapping):
            raise ValueError("prompt compiler response schema is required")
        system = (
            "You are CAPT Prompt Intelligence operating analysis-only. Output exactly one JSON object "
            "matching the supplied schema. The first character of the response MUST be { and the final "
            "character MUST be }. Do not use Markdown or code fences and do not include commentary before "
            "or after the JSON object. Never claim execution, verification, promotion, or completion. "
            "requestedCapabilities MUST be a subset of allowedCapabilities; when allowedCapabilities "
            "is empty, requestedCapabilities MUST be an empty array."
        )
        body = {
            "model": self._request_model(),
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": json.dumps(dict(payload), sort_keys=True)},
            ],
            "stream": False,
            "temperature": 0,
            "max_tokens": self.max_output_tokens,
            "response_format": {
                "type": "json_schema",
                "json_schema": {"name": "capt_prompt_stage", "strict": True, "schema": dict(response_schema)},
            },
        }
        body.update(openai_reasoning_fields(
            self.selection.provider_id, self.selection.base_url, self.selection.reasoning_effort
        ))
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        if self.api_key:
            headers["Authorization"] = "Bearer " + self.api_key
        request = urllib.request.Request(
            self.selection.base_url + "/chat/completions",
            data=json.dumps(body).encode("utf-8"),
            headers=headers,
            method="POST",
        )
        try:
            with http_client.open_url(request, timeout=self.timeout_seconds) as response:
                raw = http_client.read_bounded(response)
        except http_client.ResponseTooLarge as exc:
            # The provider may already have incurred cost; do not fall back
            # to another provider merely because the envelope was too large.
            raise CompilerResponseError(
                "COMPILER_RESPONSE_ENVELOPE_TOO_LARGE",
                "compiler response exceeded CAPT HTTP envelope capacity; usage unconfirmed",
            ) from exc
        except http.client.IncompleteRead as exc:
            raise OSError("prompt compiler response stream interrupted") from exc
        try:
            envelope = strict_json_loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "compiler response is not UTF-8") from exc
        except CompilerResponseError as exc:
            if self.selection.endpoint_class == "remote" and "malformed JSON" in str(exc):
                # A cut-off remote envelope is a transport interruption.
                raise OSError("prompt compiler response envelope interrupted") from exc
            raise
        usage = envelope.get("usage") if isinstance(envelope, dict) else None
        # Provider-reported usage, numbers only (never provider text), so a
        # pass session can log measured tokens/cost separately from estimates.
        self.last_usage = {
            k: usage[k] for k in ("prompt_tokens", "completion_tokens", "total_tokens", "cost")
            if isinstance(usage, dict) and isinstance(usage.get(k), (int, float)) and not isinstance(usage.get(k), bool)
        } if isinstance(usage, dict) else None
        return _structured_content(envelope)


_FENCED_JSON = re.compile(r"\A```(?:json)?[ \t]*\n(?P<body>.*)\n```\Z", re.DOTALL | re.IGNORECASE)
_MAX_JSON_DEPTH = 32


class CompilerResponseError(ValueError):
    """A classified, safe-to-persist provider response failure (IC-13).

    ``code`` distinguishes refusal, filtering, truncation and malformed output
    so diagnostics never conflate them. Messages never echo provider text.
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


def _reject_duplicates(pairs: list) -> dict:
    out: dict = {}
    for key, value in pairs:
        if key in out:
            raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "duplicate JSON key in compiler response")
        out[key] = value
    return out


def _reject_constant(_name: str) -> Any:
    raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "non-finite number in compiler response")


def _check_depth(value: Any, depth: int = 0) -> None:
    if depth > _MAX_JSON_DEPTH:
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "compiler response nesting exceeds bound")
    if isinstance(value, dict):
        for item in value.values():
            _check_depth(item, depth + 1)
    elif isinstance(value, list):
        for item in value:
            _check_depth(item, depth + 1)


def strict_json_loads(text: str) -> Any:
    """json.loads that rejects duplicate keys at any depth, NaN/Infinity, and deep nesting."""
    try:
        value = json.loads(text, object_pairs_hook=_reject_duplicates, parse_constant=_reject_constant)
    except CompilerResponseError:
        raise
    except (json.JSONDecodeError, RecursionError) as exc:
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "malformed JSON in compiler response") from exc
    _check_depth(value)
    return value


_ACCEPTED_FINISH_REASONS = frozenset({"stop", None})


def _structured_content(envelope: Any) -> Mapping[str, Any]:
    """Extract exactly one JSON object from a chat-completions envelope.

    Every malformed shape maps to a classified CompilerResponseError (a
    ValueError), so FailoverPromptCompiler records a safe diagnostic and the
    proposal degrades to compiler_unavailable. Unknown completion states fail
    closed: a ``content_filter`` or ``length`` finish is never accepted even
    when the partial content happens to parse (IC-13, B10).
    """
    choices = envelope.get("choices") if isinstance(envelope, dict) else None
    first_choice = choices[0] if isinstance(choices, list) and choices else None
    if not isinstance(first_choice, dict):
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "prompt compiler returned no completion choice")
    finish = first_choice.get("finish_reason")
    if finish == "length":
        raise CompilerResponseError("STRUCTURED_RESPONSE_TRUNCATED",
                                    "prompt compiler structured response truncated at output token limit")
    if finish == "content_filter":
        raise CompilerResponseError("STRUCTURED_RESPONSE_FILTERED", "prompt compiler response was content-filtered")
    if finish not in _ACCEPTED_FINISH_REASONS:
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "prompt compiler finished in an unsupported state")
    message = first_choice.get("message")
    if not isinstance(message, dict):
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "prompt compiler returned no message")
    if isinstance(message.get("refusal"), str) and message["refusal"].strip():
        # Never copy refusal text: it can echo prompt fragments.
        raise CompilerResponseError("STRUCTURED_RESPONSE_REFUSED", "prompt compiler refused the structured stage")
    content = message.get("content")
    if not isinstance(content, str) or not content.strip():
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "prompt compiler returned no structured content")
    text = content.strip()
    # Some local OpenAI-compatible servers ignore response_format and wrap the
    # object in one Markdown fence. Unwrap only a fence spanning the whole
    # reply; any prose before or after the object still fails closed.
    fenced = _FENCED_JSON.match(text)
    if fenced:
        text = fenced.group("body").strip()
    result = strict_json_loads(text)
    if not isinstance(result, dict):
        raise CompilerResponseError("STRUCTURED_RESPONSE_INVALID", "prompt compiler stage output must be an object")
    return result


class PolicyBoundPromptCompiler:
    """One compiler route whose limits come from operator policy, per session (G03).

    The governor is rebuilt for every compile step and seeded from the
    session's durable accounting (committed calls plus failed attempts), so a
    daemon restart neither resets nor double-counts the session's usage.
    """

    def __init__(self, selection: PromptCompilerSelection, api_key: str, ui_config_dir: Optional[Path]) -> None:
        from capt_runtime.prompt_compiler import CompilerProvider
        self.selection = selection
        self._api_key = api_key
        self._ui = Path(ui_config_dir) if ui_config_dir is not None else None
        self._provider = CompilerProvider(selection.provider_id, selection.model, selection.endpoint_class)

    def limits(self):
        from desktop.prompt_compiler_policy import limits_for
        return limits_for(self.selection.endpoint_class, self.selection.provider_id, self.selection.model, self._ui)

    def governor_for(self, session: Any) -> TokenCostGovernor:
        from capt_runtime.prompt_compiler.attempts import session_spend
        limits = self.limits()
        governor = TokenCostGovernor(
            max_tokens_per_session=limits.max_tokens,
            max_cost_usd_per_session=limits.max_cost_usd if limits.max_cost_usd is not None else float("inf"),
            max_requests_per_session=limits.max_requests,
            max_output_tokens_per_request=_DEFAULT_COMPILER_MAX_OUTPUT_TOKENS,
        )
        spent = session_spend(session)
        governor.consumed_requests = spent["requests"]
        governor.consumed_tokens = spent["tokens"]
        governor.consumed_cost_usd = spent["costUsd"]
        return governor

    def build(self, request: Any):
        from capt_runtime.prompt_compiler import BoundedPromptCompilerRunner, PromptCompiler
        limits = self.limits()
        return PromptCompiler(
            runner=BoundedPromptCompilerRunner(
                OpenAICompatiblePromptCompilerTransport(
                    self.selection, api_key=self._api_key,
                    max_output_tokens=_DEFAULT_COMPILER_MAX_OUTPUT_TOKENS,
                ),
                governor=self.governor_for(getattr(request, "session", None)),
                max_estimated_prompt_tokens_per_request=_COMPILER_MAX_ESTIMATED_INPUT_TOKENS,
                pricing=limits.pricing,
            ),
            provider=self._provider,
            remote_compilation_authorized=self.selection.remote_authorized,
        )

    def compile(self, request):
        return self.build(request).compile(request)


def _compiler_from_selection(selection: PromptCompilerSelection, ui_config_dir: Optional[Path] = None):
    api_key = ""
    if selection.endpoint_class == "remote":
        api_key = resolve_secret(selection.provider_id, selection.key_ref)
        if not api_key:
            return None
    return PolicyBoundPromptCompiler(selection, api_key, ui_config_dir)


def _failure_code(exc: BaseException) -> str:
    """Safe diagnostic classification; never persist provider response bodies.

    Upstream HTTP exceptions can include credentials, URLs, and echoed prompt
    fragments in their text. This function deliberately stores none of them.
    """
    if isinstance(exc, urllib.error.HTTPError):
        return "HTTP_" + str(exc.code)
    if isinstance(exc, (TimeoutError,)):
        return "TIMEOUT"
    if isinstance(exc, urllib.error.URLError):
        return "NETWORK_UNREACHABLE"
    if isinstance(exc, OSError):
        return "TRANSPORT_UNAVAILABLE"
    if isinstance(exc, CompilerResponseError):
        return exc.code
    from capt_runtime.prompt_compiler.attempts import failure_code
    # Allowlisted CAPT codes (policy refusal, ceilings, context limit).
    return failure_code(exc)


def _failure_of(exc: BaseException, provider_id: str) -> dict:
    """Sanitized failure evidence for the runtime; never exception text."""
    failure = dict(getattr(exc, "capt_failure", None) or {
        "code": _failure_code(exc), "transport": getattr(exc, "capt_transport", "sent")})
    if failure.get("code") in (None, "STRUCTURED_RESPONSE_INVALID", "TRANSPORT_UNAVAILABLE", "UNKNOWN_FAILURE"):
        failure["code"] = _failure_code(exc)
    failure["providerCodes"] = [provider_id + ": " + _failure_code(exc)]
    return failure


def _unavailable_result(request: Any, diagnostics: list[str], failure: Optional[dict] = None):
    from capt_runtime.prompt_compiler import PromptCompiler
    proposal = PromptCompiler().compile(request)
    if proposal.status != "compiler_unavailable":
        return proposal
    if failure is not None:
        proposal = replace(proposal, failure=failure)
    note = (
        "No complete model-backed Prompt Intelligence upgrade was recorded. "
        + "; ".join(diagnostics[:8])
        + ". Original operator prompt preserved. An attempted remote call may have incurred usage; repair the compiler or select Use Original."
    )
    return replace(proposal, rationale=proposal.rationale + " " + note)


def _outcome_uncertain(exc: BaseException, code: str) -> bool:
    """True when a remote request may have been processed (and charged).

    A refused connection (URLError before send) is certain: nothing was
    processed. A timeout, an interrupted response, or a 5xx after send is not.
    """
    if code in ("TIMEOUT", "COMPILER_RESPONSE_ENVELOPE_TOO_LARGE"):
        return True
    if isinstance(exc, urllib.error.HTTPError):
        return exc.code >= 500
    if isinstance(exc, urllib.error.URLError):
        return isinstance(getattr(exc, "reason", None), TimeoutError)
    if isinstance(exc, OSError):
        return "interrupted" in str(exc)
    return False


class UnavailablePromptCompiler:
    """Persist a truthful proposal when operator-selected compilers cannot run."""

    def __init__(self, reason: str) -> None:
        self.reason = reason

    def compile(self, request):
        return _unavailable_result(request, [self.reason])


class FailoverPromptCompiler:
    """Try configured compiler preferences in order without weakening authority checks."""

    def __init__(self, compilers: list[Any]) -> None:
        self._compilers = tuple(compilers)

    def compile(self, request):
        diagnostics: list[str] = []
        failure: Optional[dict] = None
        for compiler in self._compilers:
            try:
                return compiler.compile(request)
            except AuthorityViolation:
                raise
            except (OSError, TimeoutError, ValueError) as exc:
                provider = getattr(compiler, "_provider", None)
                provider_id = getattr(provider, "provider_id", "unknown") or "unknown"
                code = _failure_code(exc)
                # Provider IDs are from the local registry; exception strings
                # are never copied into the durable prompt/ledger.
                diagnostics.append(provider_id + ": " + code)
                prior_codes = (failure or {}).get("providerCodes", [])
                failure = _failure_of(exc, provider_id)
                failure["providerCodes"] = prior_codes + failure["providerCodes"]
                if getattr(provider, "endpoint_class", "") == "remote" and _outcome_uncertain(exc, code):
                    # B19: the remote request may have been accepted and
                    # billed. Never fail over to another provider on an
                    # uncertain outcome; stop and report usage as unknown.
                    diagnostics.append(
                        "stopped: remote outcome uncertain (usage unknown, not zero); "
                        "no fallback compiler was tried"
                    )
                    break
                spent = (failure.get("attemptMetering") or {}).get("providerCalls", 0)
                if spent:
                    # G03: this attempt already used this provider; switching
                    # mid-session would split one session across providers.
                    diagnostics.append("stopped: attempt already dispatched; no fallback compiler was tried")
                    break
        return _unavailable_result(
            request, diagnostics or ["No usable configured Prompt Intelligence compiler"], failure
        )


class RequestBoundPromptCompiler:
    # Use the operator-selected execution provider/model when no compiler override exists.
    def __init__(self, ui_config_dir: Path) -> None:
        self._ui = Path(ui_config_dir)

    def compile(self, request):
        from capt_runtime.prompt_compiler import PromptCompiler

        providers = _load_providers(self._ui)
        selection = _selection(
            providers,
            str(getattr(request, "execution_provider", "") or ""),
            str(getattr(request, "execution_model", "") or ""),
            remote_authorized=True,
            reasoning_effort=str(getattr(request, "reasoning_effort", "") or ""),
        )
        if selection is None:
            return _unavailable_result(request, ["Selected provider/model is not configured as a compiler"])
        if selection.endpoint_class == "remote" and not bool(
            getattr(request, "remote_compilation_authorized", False)
        ):
            raise AuthorityViolation("REMOTE_COMPILATION_NOT_AUTHORIZED")
        compiler = _compiler_from_selection(selection, self._ui)
        if compiler is None:
            return _unavailable_result(request, ["Compiler credential unavailable"],
                                       {"code": "COMPILER_CREDENTIAL_UNAVAILABLE", "transport": "not_dispatched"})
        try:
            return compiler.compile(request)
        except AuthorityViolation:
            raise
        except (OSError, TimeoutError, ValueError) as exc:
            # Enhancement is advisory; expose a safe, actionable reason.
            # Never silently switch execution providers or copy error bodies.
            return _unavailable_result(
                request, [selection.provider_id + ": " + _failure_code(exc)],
                _failure_of(exc, selection.provider_id),
            )


def build_prompt_compiler(ui_config_dir: Path):
    # Construct the compiler without inventing a hidden second model selection.
    ui = Path(ui_config_dir)
    explicit = ui / "prompt-compiler.json"
    compilers = []
    for selection in select_prompt_compiler_preferences(ui):
        compiler = _compiler_from_selection(selection, ui)
        if compiler is not None:
            compilers.append(compiler)
    if explicit.exists():
        if not compilers:
            from capt_runtime.prompt_compiler import PromptCompiler
            return UnavailablePromptCompiler(
                "No compatible configured compiler (check provider, model, credential and network policy)"
            )
        return FailoverPromptCompiler(compilers)
    return RequestBoundPromptCompiler(ui)


def build_local_prompt_compiler(ui_config_dir: Path):
    """Backward-compatible local-only factory used by tests and safe fallback callers."""
    selection = select_local_prompt_compiler(Path(ui_config_dir))
    return _compiler_from_selection(selection, Path(ui_config_dir)) if selection is not None else None
