"""P1a wire candidate derivation, not scientific settlement.

Only exact complete visible text may cross into the independent validator.
Raw chunks are intended for the private replay ledger; this module performs
no network I/O, artifact scoring or caller-supplied zero-proof admission.
"""
from dataclasses import dataclass
from . import offline_probe_sse as wire
from .manifest_execution_contract import Call, Manifest, _require, digest

@dataclass(frozen=True,slots=True)
class WireCandidate:
    ending: str
    reason: str
    visible: str|None
    visible_digest: str|None
    generation_id: str|None
    evidence_digest: str|None
    tokens: int|None
    cost_units: int|None
    stop_phase: bool

def initial(call: Call):
    _require(type(call) is Call,"MEA_WIRE_CALL")
    return wire.initial(call.token_limit,normalize_cost=True,capture_visible=True)

def ingest(state,raw,sequence):
    _require("visible" in state,"MEA_WIRE_CAPTURE")
    return wire.ingest(state,raw,sequence)

def conclude(state,manifest: Manifest,call: Call,*,fault=None,ending_policy=2):
    """No proof of zero can be inferred from a streamed report of zero.

    A complete stop plus coherent final usage is a candidate, not a valid
    answer. Policy 2 distinguishes a provider-reported error or open deadline
    from a lost connection. Missing usage components keep full holds.
    Policy 1 is retained exclusively for historical event replay. Exact provider identity is conservative:
    aliases require a separately pinned route mapping.
    """
    _require(type(manifest) is Manifest and manifest.calls.get(call.invocation_id)==call
             and "visible" in state,"MEA_WIRE_SCOPE")
    _require(fault in {None,"deadline","connection_lost","worker_lost","dispatch_fenced","wire_bound"},
             "MEA_WIRE_FAULT")
    _require(type(ending_policy) is int and ending_policy in {1,2},"MEA_WIRE_ENDING_POLICY")
    evidence=state["chain"] if state["sequence"] else None
    usage=state["usage"] or {}
    complete=(wire.complete_usage(state) and (ending_policy==2 or
              (not state["pending"] and not state["data"])))
    if complete and fault in {"deadline","connection_lost","worker_lost"}: fault=None
    positive=bool(state["contentBytes"] or state["reasoningBytes"] or
                  state["positiveCost"] or state["observedCompletion"] or
                  (state["observedCostUnits"] or 0) or (usage.get("completion") or 0))
    observed_tokens=state["observedTokens"]
    observed_cost=state["observedCostUnits"]
    # Only complete coherent usage can replace the original holds; partial
    # positive observations are a lower bound and must not reduce liability.
    tokens=usage.get("total") if complete else None
    cost=usage.get("cost") if complete else None
    if not complete:
        if (observed_tokens or 0)>call.token_limit:tokens=observed_tokens
        if (observed_cost or 0)>call.max_cost_units:cost=observed_cost
    overrun=(state["unboundedUsage"] or (observed_tokens or 0)>call.token_limit
             or (observed_cost or 0)>call.max_cost_units
             or (usage.get("prompt") or 0)>call.input_tokens+call.overhead_tokens
             or (usage.get("completion") or 0)>call.generated_tokens)
    mismatch=(state["model"] is not None and state["model"]!=manifest.model
              or state["provider"] is not None and state["provider"]!=manifest.endpoint)
    stop=bool(overrun or mismatch or state["refusal"])
    def result(ending,reason,visible=None):
        return WireCandidate(ending,reason,visible,digest(visible.encode()) if visible is not None else None,
                             state["generationId"],evidence,tokens,cost,stop)
    if overrun:return result("failed" if positive else "indeterminate","usage_overrun")
    if mismatch:return result("failed" if positive else "indeterminate","route_mismatch")
    if ending_policy==1:
        if fault or not complete:
            return result("failed" if positive else "indeterminate",fault or "incomplete_wire")
    else:
        # A recorded provider error precedes a later close/deadline. Without
        # positive output or charge it is not proof of zero.
        if state["terminal"]=="error":
            return result("failed" if positive else "indeterminate","provider_error")
        if not complete:
            if fault=="deadline" and state["terminal"] is None:
                return result("failed","deadline")
            return result("indeterminate",fault or "incomplete_wire")
        if fault is not None:
            return result("indeterminate",fault)
    if state["finish"]!="stop":return result("failed","provider_cutoff")
    if not state["generationId"] or state["model"]!=manifest.model or state["provider"]!=manifest.endpoint:
        stop=True
        return result("failed","missing_route_identity")
    if not usage.get("prompt") or (positive and not usage.get("completion")) or (
            state["contentBytes"] and usage.get("reasoning")==usage.get("completion")):
        # Contradictory zero counters cannot release a hold.
        tokens=cost=None
        return result("failed","usage_content_conflict")
    if len(state["visible"].encode("utf-8"))!=state["contentBytes"]:
        return result("failed","visible_capture_conflict")
    return result("wire_complete","complete_visible",state["visible"])
