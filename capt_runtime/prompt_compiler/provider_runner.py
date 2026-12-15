"""Local-first compiler-provider policy and bounded analysis-only dispatch."""
from __future__ import annotations

import json
from typing import Any, Callable, Mapping, Optional

from ..errors import AuthorityViolation
from ..resource_governor import TokenCostGovernor
from .models import CompilerProvider, PromptCompileRequest, PromptStageName
from .stages import (
    StructuredStageResult,
    stage_instructions,
    stage_response_schema,
)


class PromptCompilerProviderPolicy:
    def resolve(
        self,
        *,
        local_available: bool,
        remote_allowed: bool = False,
        requested_remote: str = "",
        local_provider: str = "local",
        local_model: str = "",
    ) -> CompilerProvider:
        if requested_remote and remote_allowed:
            return CompilerProvider(requested_remote, "", "remote")
        if local_available:
            return CompilerProvider(local_provider, local_model, "local")
        if requested_remote and not remote_allowed:
            raise AuthorityViolation("REMOTE_COMPILATION_NOT_AUTHORIZED")
        raise AuthorityViolation("NO_PERMITTED_COMPILER_PROVIDER")


class BoundedPromptCompilerRunner:
    """Dispatch one structured compiler stage under the existing resource governor."""

    def __init__(
        self,
        transport: Callable[[Mapping[str, Any]], Mapping[str, Any]],
        *,
        governor: Optional[TokenCostGovernor] = None,
        max_estimated_prompt_tokens_per_request: Optional[int] = None,
        pricing: Optional[tuple] = None,
    ) -> None:
        self._transport = transport
        self._governor = governor
        # Operator-declared (input, output) USD per million tokens. Used only
        # when the provider does not report cost, so a hosted spend ceiling
        # never silently measures $0 for an unpriced route.
        if pricing is not None:
            if (not isinstance(pricing, tuple) or len(pricing) != 2 or any(
                    isinstance(p, bool) or not isinstance(p, (int, float)) or p != p or p < 0 or p == float("inf")
                    for p in pricing)):
                raise ValueError("COMPILER_PRICING_INVALID")
            pricing = (float(pricing[0]), float(pricing[1]))
        self._pricing = pricing
        if max_estimated_prompt_tokens_per_request is not None and (
            isinstance(max_estimated_prompt_tokens_per_request, bool)
            or not isinstance(max_estimated_prompt_tokens_per_request, int)
            or max_estimated_prompt_tokens_per_request <= 0
        ):
            raise ValueError("COMPILER_PROMPT_TOKEN_BOUND_INVALID")
        self._max_prompt_tokens = max_estimated_prompt_tokens_per_request

    @staticmethod
    def _estimate_tokens(value: Any) -> int:
        encoded = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        return max(1, (len(encoded) + 3) // 4)
    @staticmethod
    def instructions(stage: PromptStageName) -> str:
        return stage_instructions(stage)

    def dispatch(
        self,
        stage: PromptStageName,
        request: PromptCompileRequest,
        provider: CompilerProvider,
        *,
        step: str,
        pass_no: int,
        instructions: str,
        schema: Mapping[str, Any],
        current_prompt: Optional[str] = None,
        stage_context: Optional[Mapping[str, Any]] = None,
    ) -> tuple[Mapping[str, Any], dict[str, Any]]:
        """One bounded analysis-only call for a pass step (capt.passes/1).

        Returns the raw structured output and a meter. Estimated tokens are
        chars/4 of the canonical payload and output; reported tokens and cost
        are copied only when the transport exposes the provider's usage.
        """
        payload = {
            "stage": stage.value,
            "step": step,
            "pass": pass_no,
            "analysisOnly": True,
            "instructions": instructions,
            "responseSchema": dict(schema),
            "originalPrompt": request.original_prompt,
            "currentPrompt": current_prompt or request.original_prompt,
            "targetRoot": request.target_root,
            "mode": request.mode,
            "allowedCapabilities": list(request.requested_capabilities),
            "compilerProvider": {
                "provider": provider.provider_id,
                "model": provider.model,
                "endpointClass": provider.endpoint_class,
            },
        }
        if stage_context is not None:
            payload["stageContext"] = dict(stage_context)
        prompt_tokens = self._estimate_tokens(payload)
        if self._max_prompt_tokens is not None and prompt_tokens > self._max_prompt_tokens:
            exc = ValueError(
                f"COMPILER_STAGE_CONTEXT_LIMIT: {prompt_tokens} estimated input tokens "
                f"> {self._max_prompt_tokens} per-request budget"
            )
            exc.capt_transport = "not_dispatched"  # type: ignore[attr-defined]
            raise exc
        try:
            if self._governor is not None:
                self._governor.check_pre_dispatch(prompt_tokens)
        except Exception as exc:
            exc.capt_transport = "not_dispatched"  # type: ignore[attr-defined]
            raise
        try:
            output = self._transport(payload)
        except Exception as exc:
            # The request may have reached the provider. Keep only numbers
            # the transport parsed from a provider usage block, if any.
            exc.capt_transport = "sent"  # type: ignore[attr-defined]
            failed_usage = self._usage(getattr(self._transport, "last_usage", None), prompt_tokens, 0)
            complete = failed_usage[2] == "reported" or (failed_usage[0] is not None and failed_usage[1] is not None)
            exc.capt_failed_call_usage = failed_usage if complete else None  # type: ignore[attr-defined]
            raise
        completion_tokens = self._estimate_tokens(output)
        reported_in, reported_out, _src, cost = self._usage(
            getattr(self._transport, "last_usage", None), prompt_tokens, completion_tokens)
        if self._governor is not None:
            self._governor.record_usage(
                prompt_tokens=reported_in if reported_in is not None else prompt_tokens,
                completion_tokens=reported_out if reported_out is not None else completion_tokens,
                cost_usd=cost or 0.0,
            )
        if not isinstance(output, Mapping):
            raise ValueError("compiler stage output must be an object")
        return output, {
            "estimatedInputTokens": prompt_tokens, "estimatedOutputTokens": completion_tokens,
            "reportedInputTokens": reported_in, "reportedOutputTokens": reported_out, "costUsd": cost,
            "costSource": _src,
        }

    def _usage(self, usage: Any, est_in: int, est_out: int):
        """(reported_in, reported_out, cost_source, cost_usd) from provider numbers or declared pricing."""
        reported_in = reported_out = cost = None
        source = None
        if isinstance(usage, Mapping):
            if isinstance(usage.get("prompt_tokens"), int) and not isinstance(usage.get("prompt_tokens"), bool):
                reported_in = int(usage["prompt_tokens"])
            if isinstance(usage.get("completion_tokens"), int) and not isinstance(usage.get("completion_tokens"), bool):
                reported_out = int(usage["completion_tokens"])
            if isinstance(usage.get("cost"), (int, float)) and not isinstance(usage.get("cost"), bool):
                cost, source = float(usage["cost"]), "reported"
        if cost is None and self._pricing is not None and (reported_in is not None or est_out):
            tokens_in = reported_in if reported_in is not None else est_in
            tokens_out = reported_out if reported_out is not None else est_out
            cost = round((tokens_in * self._pricing[0] + tokens_out * self._pricing[1]) / 1_000_000, 10)
            source = "priced"
        return reported_in, reported_out, source, cost

    def run(
        self,
        stage: PromptStageName,
        request: PromptCompileRequest,
        provider: CompilerProvider,
        *,
        current_prompt: Optional[str] = None,
        stage_context: Optional[Mapping[str, Any]] = None,
    ) -> StructuredStageResult:
        prompt = current_prompt or request.original_prompt
        payload = {
            "stage": stage.value,
            "analysisOnly": True,
            "instructions": stage_instructions(stage),
            "responseSchema": stage_response_schema(stage),
            "originalPrompt": request.original_prompt,
            "currentPrompt": prompt,
            "targetRoot": request.target_root,
            "mode": request.mode,
            "allowedCapabilities": list(request.requested_capabilities),
            "compilerProvider": {
                "provider": provider.provider_id,
                "model": provider.model,
                "endpointClass": provider.endpoint_class,
            },
        }
        if stage_context is not None:
            payload["stageContext"] = dict(stage_context)
        prompt_tokens = self._estimate_tokens(payload)
        if self._max_prompt_tokens is not None and prompt_tokens > self._max_prompt_tokens:
            # This is an independent per-request input bound. Never convert a
            # failed bound into a fallback with unreported omitted evidence.
            raise ValueError(
                f"COMPILER_STAGE_CONTEXT_LIMIT: {prompt_tokens} estimated input tokens "
                f"> {self._max_prompt_tokens} per-request budget; "
                "reduce/partition the stage evidence or select a verified wider-context model"
            )
        if self._governor is not None:
            self._governor.check_pre_dispatch(prompt_tokens)
        output = self._transport(payload)
        if self._governor is not None:
            self._governor.record_usage(
                prompt_tokens=prompt_tokens,
                completion_tokens=self._estimate_tokens(output),
                cost_usd=0.0,
            )
        result = StructuredStageResult.from_model_output(output)
        if result.stage != stage:
            raise ValueError("compiler stage response identity mismatch")
        return result
