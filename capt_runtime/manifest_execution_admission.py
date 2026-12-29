"""Pure admission predicates for a committed manifest.

This is an effect-free policy layer, not an authority boundary. RuntimeService
must build the projection from authenticated ledger events, evaluate and commit
under the same transaction, and revalidate expiry/revocation at the send fence.
No caller-supplied state, time, proof, or approval is authoritative.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping

from .manifest_execution_contract import (
    Call, Liability, Manifest, ManifestDenied, _integer, _require, _string, _SHA,
)

OPEN = frozenset({"reserved", "started"})
REISSUABLE = frozenset({"never_dispatched_proven", "refused_zero_proven"})
TERMINAL = frozenset({"succeeded", "failed", "indeterminate", *REISSUABLE})
ALL_STATES = OPEN | TERMINAL
REISSUE_WINDOW_SECONDS = 24 * 60 * 60


@dataclass(frozen=True, slots=True)
class Attempt:
    state: str
    reserved_at_epoch: int
    settled_at_epoch: int | None = None
    evidence_hash: str | None = None
    reported_tokens: int | None = None
    reported_cost_units: int | None = None

    def __post_init__(self) -> None:
        _require(self.state in ALL_STATES, "MEA_ATTEMPT_STATE")
        _integer(self.reserved_at_epoch, 1)
        if self.state in TERMINAL:
            _integer(self.settled_at_epoch, self.reserved_at_epoch)
            _string(self.evidence_hash, _SHA)
            for value in (self.reported_tokens, self.reported_cost_units):
                if value is not None:
                    _integer(value)
            if self.state in REISSUABLE:
                _require(self.reported_tokens in (None, 0) and self.reported_cost_units in (None, 0),
                         "MEA_ZERO_PROOF_CONFLICT")
        else:
            _require(self.reported_tokens is None and self.reported_cost_units is None,
                     "MEA_OPEN_USAGE")
            _require(self.settled_at_epoch is None and self.evidence_hash is None,
                     "MEA_OPEN_TERMINAL_FIELDS")


@dataclass(frozen=True, slots=True)
class Admission:
    invocation: Call
    attempt_id: str
    projected_liability: Liability


def _chain(manifest: Manifest, call: Call, attempts: Mapping[str, Attempt]) -> tuple[Attempt, ...]:
    result = []
    ids = (call.invocation_id, *call.reissues)
    for index, attempt_id in enumerate(ids):
        record = attempts.get(attempt_id)
        if record is None:
            _require(not any(a in attempts for a in ids[index+1:]), "MEA_ATTEMPT_GAP")
            break
        if result:
            previous = result[-1]
            _require(previous.state in REISSUABLE and
                     record.reserved_at_epoch >= previous.settled_at_epoch and
                     record.reserved_at_epoch < result[0].reserved_at_epoch + REISSUE_WINDOW_SECONDS,
                     "MEA_REISSUE_HISTORY")
        result.append(record)
    return tuple(result)


def evaluate_admission(manifest: Manifest, *, attempt_id: str, now_epoch: int,
                       revoked: bool, attempts: Mapping[str, Attempt],
                       omitted: frozenset[str], stopped_rows: frozenset[str],
                       liability: Liability) -> Admission:
    """Calculate eligibility against one trusted ledger projection.

    Omitted IDs are authorized protocol omissions already verified and recorded
    by RuntimeService. Stopped rows are explicit recorded terminal decisions.
    A missing or unproven provider outcome must project as indeterminate, never
    as one of the two proven-zero states. The evidence digest is a reference,
    not proof verification. Nothing in this function issues a permit.
    """
    now = _integer(now_epoch, 1)
    _require(type(revoked) is bool and not revoked, "MEA_REVOKED")
    _require(now < manifest.expires_at_epoch, "MEA_EXPIRED")
    _require(attempt_id in manifest.attempts, "MEA_UNKNOWN_ATTEMPT")
    _require(attempt_id not in attempts, "MEA_REPLAY")
    _require(set(attempts) <= set(manifest.attempts) and
             omitted <= manifest.calls.keys() and stopped_rows <= manifest.rows.keys(),
             "MEA_PROJECTION_SCOPE")
    _require(all(isinstance(a, Attempt) and a.reserved_at_epoch <= now and
                 (a.settled_at_epoch is None or a.settled_at_epoch <= now)
                 for a in attempts.values()), "MEA_PROJECTION_TIME")
    chains = {i: _chain(manifest, call, attempts) for i, call in manifest.calls.items()}
    _require(all(not chains[i] for i in omitted), "MEA_OMISSION_ALREADY_ATTEMPTED")
    def omission_required(i: str) -> bool:
        c = manifest.calls[i]
        workers = [a for a in manifest.calls.values() if a.row_id == c.row_id and a.call_role == "work"]
        return (c.call_role == "finalizer" and bool(workers) and all(
            chains[a.invocation_id] and chains[a.invocation_id][-1].state == "failed" for a in workers))
    _require(all(omission_required(i) for i in omitted), "MEA_OMISSION_PREDICATE")
    call = manifest.calls[manifest.attempts[attempt_id]]
    row = manifest.rows[call.row_id]
    chain = chains[call.invocation_id]
    _require(call.invocation_id not in omitted, "MEA_OMITTED")
    _require(not omission_required(call.invocation_id), "MEA_FINALIZER_NOT_REQUIRED")
    _require(call.row_id not in stopped_rows, "MEA_ROW_STOPPED")
    ids = (call.invocation_id, *call.reissues)
    _require(len(chain) < len(ids) and ids[len(chain)] == attempt_id, "MEA_ATTEMPT_ORDER")
    if chain:
        _require(chain[-1].state in REISSUABLE, "MEA_REISSUE_STATE")
        _require(now < chain[0].reserved_at_epoch + REISSUE_WINDOW_SECONDS,
                 "MEA_REISSUE_EXPIRED")

    row_calls: dict[str, list[str]] = {r: [] for r in manifest.rows}
    for i, c in manifest.calls.items():
        row_calls[c.row_id].append(i)

    def logical_done(i: str) -> bool:
        if i in omitted:
            return True
        history = chains[i]
        return bool(history and history[-1].state in {"succeeded", "failed"})

    def exhausted(i: str) -> bool:
        history = chains[i]
        return bool(history and (
            (history[-1].state in REISSUABLE and
             (len(history) == 1 + len(manifest.calls[i].reissues)
              or now >= history[0].reserved_at_epoch + REISSUE_WINDOW_SECONDS))
            or (len(history) > 1 and history[-1].state == "reserved"
                and now >= history[0].reserved_at_epoch + REISSUE_WINDOW_SECONDS)))

    def row_done(row_id: str) -> bool:
        if row_id in stopped_rows or any(exhausted(i) or
                                        any(a.state == "indeterminate" for a in chains[i])
                                        for i in row_calls[row_id]):
            # A stop prevents new calls but cannot conceal unsettled attempts.
            return not any(a.state in OPEN for i in row_calls[row_id] for a in chains[i])
        return all(logical_done(i) for i in row_calls[row_id])

    # An indeterminate outcome immediately fences the entire row, even before
    # the explicit row-stop event is projected.
    _require(not any(a.state == "indeterminate" for i in row_calls[call.row_id] for a in chains[i]), "MEA_ROW_INDETERMINATE")

    _require(not any(exhausted(i) for i in row_calls[call.row_id]), "MEA_ROW_REISSUE_EXHAUSTED")

    _require(bool(chain) or all(chains[i] or i in omitted for i in row_calls[call.row_id]
            if manifest.calls[i].wave == call.wave and manifest.calls[i].call_sequence < call.call_sequence),
             "MEA_CALL_ORDER")
    _require(not any(
        manifest.calls[i].wave < call.wave and not logical_done(i)
        for i in row_calls[call.row_id]), "MEA_WAVE_ORDER")
    _require(not any(r.task_id == row.task_id and r.row_sequence < row.row_sequence
                     and not row_done(r.row_id) for r in manifest.rows.values()),
             "MEA_ROW_ORDER")

    task_rows: dict[str, list[str]] = {}
    task_seq: dict[str, int] = {}
    for r in manifest.rows.values():
        task_rows.setdefault(r.task_id, []).append(r.row_id)
        task_seq[r.task_id] = r.task_sequence
    started_rows = {manifest.calls[i].row_id for i,h in chains.items() if h} | {
        manifest.calls[i].row_id for i in omitted} | set(stopped_rows)
    started_tasks = {manifest.rows[r].task_id for r in started_rows}
    open_tasks = {t for t in started_tasks if not all(row_done(r) for r in task_rows[t])}
    if row.task_id not in started_tasks:
        _require(all(t in started_tasks for t,seq in task_seq.items()
                     if seq < row.task_sequence), "MEA_TASK_ORDER")
        _require(len(open_tasks) < manifest.max_open_tasks, "MEA_TASK_CONCURRENCY")
    open_attempts = sum(a.state in OPEN for a in attempts.values())
    _require(open_attempts < manifest.max_open_calls, "MEA_CALL_CONCURRENCY")
    _require(len(attempts) < manifest.attempt_ceiling, "MEA_ATTEMPT_CEILING")

    # Reconstruct conservative liability for every attempt, including settled
    # spending. A missing usage component retains its full original hold.
    tokens = cost = 0
    for i, a in attempts.items():
        c = manifest.calls[manifest.attempts[i]]
        if a.state in REISSUABLE:
            continue
        if a.state in OPEN:
            tokens += c.token_limit
            cost += c.max_cost_units
            continue
        t = c.token_limit if a.reported_tokens is None else a.reported_tokens
        u = c.max_cost_units if a.reported_cost_units is None else a.reported_cost_units
        if a.state == "indeterminate":
            t, u = max(t, c.token_limit), max(u, c.max_cost_units)
        tokens += t
        cost += u
    _require(liability.tokens >= tokens and liability.cost_units >= cost,
             "MEA_LIABILITY_UNDERSTATED")
    projected = liability.reserve(call, token_ceiling=manifest.token_ceiling,
                                  cost_ceiling=manifest.cost_ceiling_units)
    return Admission(call, attempt_id, projected)
