"""Effect-free, bounded successful-generation record wait for R0 v2.

A complete stream's C15 ending is external and immutable. This state tracks
the separate route gate and conservative observed liabilities. It does not
authorize a GET, perform network access, or release a ledger reservation.
"""
from dataclasses import dataclass, replace

from .manifest_execution_contract import ManifestDenied, _integer, _require
from .manifest_prompt_counts import qualify_success_record, validate_record_inputs
from .provider_http_evidence import GENERATION_ID, WAIT_SECONDS, RECORD_BODY_LIMIT

CADENCE_SECONDS = 5


@dataclass(frozen=True, slots=True)
class NativeRecordWait:
    generation_id: str
    ended_epoch: int
    last_epoch: int
    last_start_epoch: int | None = None
    sequence: int = 0
    in_flight: bool = False
    outcome: str = "pending"
    record_digest: str | None = None
    # Independent observed maxima. None remains unknown; never add reasoning
    # again to completion counts.
    held_prompt: int | None = None
    held_completion: int | None = None
    held_cost: int | None = None
    stop_model: bool = False

    @property
    def cutoff_epoch(self):
        return self.ended_epoch + WAIT_SECONDS

    @property
    def held_tokens(self):
        if self.held_prompt is None or self.held_completion is None:
            return None
        return self.held_prompt + self.held_completion


def start_wait(generation_id, *, ended_epoch):
    _require(type(generation_id) is str and GENERATION_ID.fullmatch(generation_id) is not None,
             "HTTP_GENERATION_ID")
    _integer(ended_epoch, 1)
    return NativeRecordWait(generation_id, ended_epoch, ended_epoch)


def expire(state, *, now):
    _integer(now, state.last_epoch)
    outcome = ("missing" if state.outcome == "pending" and now >= state.cutoff_epoch
               else state.outcome)
    return replace(state, outcome=outcome, last_epoch=now)


def begin_lookup(state, *, now):
    """Durable lookup start precedes a possible GET. No retry inside a start."""
    state = expire(state, now=now)
    _require(state.outcome == "pending" and not state.in_flight
             and (state.last_start_epoch is None or now >= state.last_start_epoch + CADENCE_SECONDS),
             "J13_RECORD_LOOKUP_NOT_DUE")
    return replace(state, sequence=state.sequence+1, in_flight=True, last_start_epoch=now)


def abandon_lookup(state, *, now, sequence):
    """A lost worker leaves a GET unresolved, not an inference retry."""
    _require(state.in_flight and sequence == state.sequence, "J13_RECORD_LOOKUP_SEQUENCE")
    return replace(expire(state, now=now), in_flight=False)


def observe_lookup(state, *, sequence, now, status, raw, body_complete, count_record, plan,
                   stream_usage, stream_cost):
    """Consume one started lookup, retaining evidence even past the cutoff.

    Incomplete, invalid, or non-200 records do not satisfy the gate. A late
    complete record can increase held evidence but cannot turn a missing gate
    into a pass. No new GET may start at/after the cutoff.
    """
    _require(state.in_flight and sequence == state.sequence, "J13_RECORD_LOOKUP_SEQUENCE")
    _require(type(body_complete) is bool and (status is not None or not body_complete)
             and type(raw) is bytes and len(raw) <= RECORD_BODY_LIMIT, "J13_RECORD_LOOKUP_BODY")
    if status is not None:
        _integer(status, 200, 599)
    state = replace(expire(state, now=now), in_flight=False)
    if status != 200 or not body_complete:
        return state, None
    call, *_ = validate_record_inputs(count_record, plan, stream_usage, stream_cost)
    try:
        evidence = qualify_success_record(count_record, plan, status=status, raw=raw,
                                          generation_id=state.generation_id,
                                          stream_usage=stream_usage, stream_cost=stream_cost)
    except ManifestDenied:
        return state, None
    def maximum(a, b):
        return b if a is None else a if b is None else max(a, b)
    prompt = maximum(state.held_prompt, evidence["heldPrompt"])
    completion = maximum(state.held_completion, evidence["heldCompletion"])
    cost = maximum(state.held_cost, evidence["heldCostUnits"])
    held_overrun = ((prompt is not None and completion is not None
                     and prompt+completion > call.token_limit)
                    or (cost is not None and cost > call.max_cost_units))
    stop = state.stop_model or evidence["stopModel"] or held_overrun
    outcome = state.outcome
    if outcome == "pending" and evidence["recordComplete"]:
        outcome = "passed" if evidence["qualificationPassed"] and not stop else "failed"
    return replace(state, outcome=outcome, record_digest=evidence["recordDigest"],
                   held_prompt=prompt, held_completion=completion, held_cost=cost,
                   stop_model=stop), evidence
