"""Strict, effect-free validation of bounded execution manifests.

This module grants no authority. Runtime integration must bind its digest to
a human approval and commit reservations in the authoritative EventStore.
No provider, filesystem, clock, or credential access occurs here.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from types import MappingProxyType
from typing import Mapping

_SHA = re.compile(r"sha256:[0-9a-f]{64}\Z")
_COMMIT = re.compile(r"[0-9a-f]{40}\Z")
_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:/-]{0,191}\Z")
MAX_MANIFEST_BYTES = 32 * 1024 * 1024


class ManifestDenied(ValueError):
    """An invalid or unauthorized manifest contract."""


def digest(raw: bytes) -> str:
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _require(condition: bool, code: str) -> None:
    if not condition:
        raise ManifestDenied(code)


def _keys(obj: object, fields: str) -> dict:
    _require(type(obj) is dict and set(obj) == set(fields.split()), "MANIFEST_FIELDS")
    return obj


def _integer(value: object, minimum: int = 0, maximum: int = 2**63 - 1) -> int:
    _require(type(value) is int and minimum <= value <= maximum, "MANIFEST_INTEGER")
    return value


def _string(value: object, pattern: re.Pattern = _ID) -> str:
    _require(type(value) is str and pattern.fullmatch(value) is not None, "MANIFEST_STRING")
    return value


def _unique_object(pairs: list) -> dict:
    obj = {}
    for key, value in pairs:
        _require(key not in obj, "MANIFEST_DUPLICATE_KEY")
        obj[key] = value
    return obj


def _id_list(value: object) -> tuple[str, ...]:
    _require(type(value) is list, "MANIFEST_LIST")
    ids = tuple(_string(v) for v in value)
    _require(len(ids) == len(set(ids)), "MANIFEST_DUPLICATE_ID")
    return ids


@dataclass(frozen=True, slots=True)
class Call:
    invocation_id: str
    row_id: str
    wave: int
    parents: tuple[str, ...]
    fallbacks: tuple[str, ...]
    reissues: tuple[str, ...]
    derivation_hash: str
    input_tokens: int
    overhead_tokens: int
    generated_tokens: int
    max_cost_nano_usd: int
    execution_seconds: int

    @property
    def token_limit(self) -> int:
        return self.input_tokens + self.overhead_tokens + self.generated_tokens


@dataclass(frozen=True, slots=True)
class Row:
    row_id: str
    task_id: str
    task_sequence: int
    row_sequence: int
    task_hash: str


@dataclass(frozen=True, slots=True)
class Manifest:
    manifest_hash: str
    schedule_hash: str
    call_list_hash: str
    spec_hash: str
    compiler_hash: str
    tokenizer_hash: str
    validator_hash: str
    build_hash: str
    credential_identity: str
    code_commit: str
    phase: str
    model: str
    endpoint: str
    precision: str
    route_hash: str
    expires_at_epoch: int
    logical_ceiling: int
    attempt_ceiling: int
    token_ceiling: int
    cost_ceiling_nano_usd: int
    max_open_tasks: int
    max_open_calls: int
    rows: Mapping[str, Row]
    calls: Mapping[str, Call]
    attempts: Mapping[str, str]


def load_manifest(raw: bytes, *, expected_digest: str, running_commit: str,
                  schedule_bytes: bytes, call_list_bytes: bytes) -> Manifest:
    """Parse a normalized manifest only after checking its exact byte commitment.

    The caller must obtain expected_digest and running_commit from trusted
    RuntimeService state, not an orchestrator payload. The source schedule/call
    bytes are bound here; deterministic normalization parity is a separate gate.
    A returned value is data, not a grant or a dispatch permit.
    """
    _require(type(raw) is bytes and 0 < len(raw) <= MAX_MANIFEST_BYTES,
             "MANIFEST_SIZE")
    _require(digest(raw) == _string(expected_digest, _SHA), "MANIFEST_DIGEST")
    try:
        obj = json.loads(raw.decode("utf-8"), object_pairs_hook=_unique_object,
                         parse_constant=lambda _: (_ for _ in ()).throw(
                             ManifestDenied("MANIFEST_NONFINITE")))
    except (UnicodeError, ValueError, RecursionError) as exc:
        if isinstance(exc, ManifestDenied):
            raise
        raise ManifestDenied("MANIFEST_JSON") from exc
    root = _keys(obj, "version schedule_hash call_list_hash spec_hash compiler_hash "
                 "tokenizer_hash validator_hash build_hash credential_identity code_commit "
                 "phase model endpoint precision route_hash expires_at_epoch logical_ceiling "
                 "attempt_ceiling token_ceiling cost_ceiling_nano_usd max_open_tasks "
                 "max_open_calls rows calls")
    _require(type(root["version"]) is int and root["version"] == 1, "MANIFEST_VERSION")
    hashes = {k: _string(root[k], _SHA) for k in (
        "schedule_hash", "call_list_hash", "spec_hash", "compiler_hash", "tokenizer_hash",
        "validator_hash", "build_hash", "credential_identity", "route_hash")}
    _require(digest(schedule_bytes) == hashes["schedule_hash"], "MANIFEST_SCHEDULE")
    _require(digest(call_list_bytes) == hashes["call_list_hash"], "MANIFEST_CALL_LIST")
    commit = _string(root["code_commit"], _COMMIT)
    _require(commit == _string(running_commit, _COMMIT), "MANIFEST_COMMIT")
    strings = {k: _string(root[k]) for k in ("phase", "model", "endpoint", "precision")}
    caps = {k: _integer(root[k], 1) for k in (
        "expires_at_epoch", "logical_ceiling", "attempt_ceiling", "token_ceiling",
        "max_open_tasks", "max_open_calls")}
    caps["cost_ceiling_nano_usd"] = _integer(root["cost_ceiling_nano_usd"])
    _require(type(root["rows"]) is list and type(root["calls"]) is list, "MANIFEST_LIST")
    rows: dict[str, Row] = {}
    positions: set[tuple[int, int]] = set()
    task_sequences: dict[str, int] = {}
    sequence_tasks: dict[int, str] = {}
    for item in root["rows"]:
        r = _keys(item, "row_id task_id task_sequence row_sequence task_hash")
        row = Row(_string(r["row_id"]), _string(r["task_id"]),
                  _integer(r["task_sequence"], 1), _integer(r["row_sequence"], 1),
                  _string(r["task_hash"], _SHA))
        pos = (row.task_sequence, row.row_sequence)
        _require(row.row_id not in rows and pos not in positions, "MANIFEST_ROW_DUPLICATE")
        _require(task_sequences.setdefault(row.task_id, row.task_sequence) == row.task_sequence
                 and sequence_tasks.setdefault(row.task_sequence, row.task_id) == row.task_id,
                 "MANIFEST_TASK_SEQUENCE")
        rows[row.row_id] = row
        positions.add(pos)
    _require(bool(rows), "MANIFEST_EMPTY")
    _require(set(sequence_tasks) == set(range(1, len(sequence_tasks) + 1)),
             "MANIFEST_TASK_GAP")
    for task_seq in sequence_tasks:
        seqs = {p[1] for p in positions if p[0] == task_seq}
        _require(seqs == set(range(1, len(seqs) + 1)), "MANIFEST_ROW_GAP")
    calls: dict[str, Call] = {}
    attempts: dict[str, str] = {}
    waves: dict[str, set[int]] = {r: set() for r in rows}
    for item in root["calls"]:
        c = _keys(item, "invocation_id row_id wave parents fallbacks reissues "
                  "derivation_hash input_tokens overhead_tokens generated_tokens "
                  "max_cost_nano_usd execution_seconds")
        call = Call(_string(c["invocation_id"]), _string(c["row_id"]),
                    _integer(c["wave"], 1), _id_list(c["parents"]), _id_list(c["fallbacks"]),
                    _id_list(c["reissues"]), _string(c["derivation_hash"], _SHA),
                    _integer(c["input_tokens"]), _integer(c["overhead_tokens"]),
                    _integer(c["generated_tokens"], 1), _integer(c["max_cost_nano_usd"]),
                    _integer(c["execution_seconds"], 1))
        _require(call.row_id in rows, "MANIFEST_UNKNOWN_ROW")
        _require(call.reissues == tuple(call.invocation_id + "-R" + str(i)
                                       for i in range(1, len(call.reissues) + 1))
                 and len(call.reissues) <= 2, "MANIFEST_REISSUE_IDS")
        for attempt in (call.invocation_id, *call.reissues):
            _require(attempt not in attempts, "MANIFEST_ATTEMPT_DUPLICATE")
            attempts[attempt] = call.invocation_id
        calls[call.invocation_id] = call
        waves[call.row_id].add(call.wave)
    for wave_set in waves.values():
        _require(bool(wave_set) and wave_set == set(range(1, len(wave_set) + 1)),
                 "MANIFEST_WAVE_GAP")
    for call in calls.values():
        _require(not (set(call.parents) & set(call.fallbacks)), "MANIFEST_PARENT_OVERLAP")
        for parent in (*call.parents, *call.fallbacks):
            source = calls.get(parent)
            _require(source is not None and source.row_id == call.row_id and source.wave < call.wave,
                     "MANIFEST_PARENT_BOUNDARY")
    _require(len(calls) == caps["logical_ceiling"], "MANIFEST_LOGICAL_CEILING")
    _require(len(attempts) == caps["attempt_ceiling"], "MANIFEST_ATTEMPT_CEILING")
    _require(sum(c.token_limit for c in calls.values()) <= caps["token_ceiling"],
             "MANIFEST_TOKEN_CEILING")
    _require(sum(c.max_cost_nano_usd for c in calls.values()) <= caps["cost_ceiling_nano_usd"],
             "MANIFEST_COST_CEILING")
    _require(caps["max_open_tasks"] <= len(task_sequences)
             and caps["max_open_calls"] <= len(calls), "MANIFEST_CONCURRENCY_CEILING")
    return Manifest(expected_digest, **hashes, code_commit=commit, **strings, **caps,
                    rows=MappingProxyType(rows), calls=MappingProxyType(calls),
                    attempts=MappingProxyType(attempts))


@dataclass(frozen=True, slots=True)
class Liability:
    """Conservative token and money accounting in discrete integer units."""
    tokens: int
    nano_usd: int

    def __post_init__(self) -> None:
        _integer(self.tokens)
        _integer(self.nano_usd)

    def reserve(self, call: Call, *, token_ceiling: int, cost_ceiling: int) -> Liability:
        _integer(token_ceiling)
        _integer(cost_ceiling)
        tokens = self.tokens + call.token_limit
        cost = self.nano_usd + call.max_cost_nano_usd
        _require(tokens <= token_ceiling, "MANIFEST_TOKEN_LIABILITY")
        _require(cost <= cost_ceiling, "MANIFEST_COST_LIABILITY")
        return Liability(tokens, cost)

    def settle(self, call: Call, *, reported_tokens: int | None,
               reported_cost: int | None, indeterminate: bool) -> Liability:
        """Replace ONE previously held reservation with actual liability.

        Runtime must ensure the reservation exists and is settled at most once.
        Unknown components retain their entire hold. Overruns are retained in
        full, never clipped; caller must fence subsequent admission on overrun.
        """
        _require(type(indeterminate) is bool, "MANIFEST_SETTLEMENT_STATE")
        _require(self.tokens >= call.token_limit and self.nano_usd >= call.max_cost_nano_usd,
                 "MANIFEST_RESERVATION_MISSING")
        known_tokens = None if reported_tokens is None else _integer(reported_tokens)
        known_cost = None if reported_cost is None else _integer(reported_cost)
        tokens = max(call.token_limit, known_tokens or 0) if indeterminate else (
            call.token_limit if known_tokens is None else known_tokens)
        cost = max(call.max_cost_nano_usd, known_cost or 0) if indeterminate else (
            call.max_cost_nano_usd if known_cost is None else known_cost)
        return Liability(self.tokens - call.token_limit + tokens,
                         self.nano_usd - call.max_cost_nano_usd + cost)
