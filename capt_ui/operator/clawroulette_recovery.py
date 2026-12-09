"""Read-only, opt-in historical send evidence from an isolated R3 journal."""

from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import stat
from typing import Callable

from capt_runtime.aggregates.tool_execution import ToolExecutionAggregate
from capt_runtime.contracts import canonical_json, require
from capt_runtime.errors import AuthorityViolation, ContractViolation
from capt_runtime.tool_broker import ToolBroker
from capt_runtime.tools.adapters.clawroulette import FixtureSeat, RoomEffect, SEND, TOOL
from capt_ui.operator.clawroulette import (
    ClawRouletteError,
    _configuration,
    _private_directory,
    _read_file,
)

_MAX_DB = 128 * 1024 * 1024


class RecoveryIntegrityError(ValueError):
    """The caller did not supply the original authorized fixture binding."""


def _sha(value: str | bytes) -> str:
    raw = value if isinstance(value, bytes) else value.encode("utf-8")
    return "sha256:" + hashlib.sha256(raw).hexdigest()


def _identity(path: Path, *, directory: bool = False) -> tuple[int, int]:
    s = path.lstat()
    if (
        s.st_uid != os.getuid()
        or s.st_mode & 0o077
        or (
            not stat.S_ISDIR(s.st_mode)
            if directory
            else not stat.S_ISREG(s.st_mode) or s.st_nlink != 1 or s.st_size > _MAX_DB
        )
    ):
        raise RecoveryIntegrityError("unsafe fixture state identity")
    return s.st_dev, s.st_ino


@dataclass(frozen=True)
class HistoricalSendAnchor:
    seat: FixtureSeat
    state: Path
    directory_identity: tuple[int, int]
    journal_identity: tuple[int, int]
    execution_id: str
    operator_id: str
    fingerprint: str
    effect: RoomEffect
    after_event: int
    request_json: str


@dataclass(frozen=True)
class HistoricalSendResult:
    classification: str
    kind: str | None = None
    sequence: int | None = None
    wire_digest: str | None = None
    # No payload, secret, file path, authorization or settlement in this result.


@contextmanager
def _journal(state: Path):
    # Pinned R3 is rollback-journal mode, not WAL. A clean read-only SQLite
    # connection cannot roll back a hot transaction; absence of evidence is
    # never inferred from unavailable storage.
    if any(
        os.path.lexists(state / f"transport.sqlite{suffix}")
        for suffix in ("-wal", "-shm")
    ):
        raise RecoveryIntegrityError("unexpected fixture journal sidecar")
    with closing(
        sqlite3.connect(
            (state / "transport.sqlite").as_uri() + "?mode=ro", uri=True, timeout=0.25
        )
    ) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("BEGIN")
        yield db


def _config_matches(state: Path, seat: FixtureSeat) -> None:
    encoded = _configuration(state, seat.endpoint, seat.room_id)
    if (
        _sha(encoded) != seat.config_digest
        or json.loads(encoded).get("room") != seat.room_id
    ):
        raise RecoveryIntegrityError("fixture route identity drift")


def capture_send_anchor(
    seat: FixtureSeat,
    state: Path,
    request: dict,
    *,
    operator_id: str,
) -> HistoricalSendAnchor:
    """Trusted fixture orchestration only, before explicit dispatch/enqueue.

    This is not authority and cannot be reconstructed after an interruption.
    Capture while the fixture seat is quiescent and obeys its exclusive lock.
    """
    effect = RoomEffect.from_request(request, seat)
    if effect.operation != SEND:
        raise RecoveryIntegrityError("historical fixture supports send only")
    state = _private_directory(state)
    directory, journal = (
        _identity(state, directory=True),
        _identity(state / "transport.sqlite"),
    )
    _config_matches(state, seat)
    with _journal(state) as db:
        if db.execute(
            "SELECT 1 FROM commands WHERE id=? OR state IN ('queued','inflight','unknown') LIMIT 1",
            (effect.command_id,),
        ).fetchone():
            raise RecoveryIntegrityError(
                "fixture anchor must precede any possible send"
            )
        # Upstream send admission stores the command's original authenticated local
        # member. Capture additionally checks the seat journal membership now.
        local = dict(
            db.execute(
                "SELECT k,v FROM state WHERE k IN ('member','hostId','phase','room')"
            )
        )
        if (
            local.get("member") != effect.member_id
            or local.get("hostId") != seat.host_member_id
            or local.get("phase") != "active"
            or (local.get("room") or seat.room_id) != seat.room_id
        ):
            raise RecoveryIntegrityError("fixture seat not admitted at anchor")
        cursor = db.execute("SELECT COALESCE(MAX(n),0) FROM events").fetchone()[0]
    return HistoricalSendAnchor(
        seat,
        state,
        directory,
        journal,
        ToolBroker.execution_id(request["idempotencyKey"]),
        operator_id,
        request["operationFingerprint"],
        effect,
        cursor,
        canonical_json(request),
    )


def _row_json(value: str) -> dict:
    data = json.loads(value)
    if not isinstance(data, dict):
        raise RecoveryIntegrityError("malformed fixture journal record")
    return data


def _historical_send(
    db: sqlite3.Connection, anchor: HistoricalSendAnchor
) -> HistoricalSendResult:
    effect = anchor.effect
    row = db.execute(
        "SELECT * FROM commands WHERE id=?", (effect.command_id,)
    ).fetchone()
    if row is None:
        return HistoricalSendResult("no_proof")
    body = _row_json(row["body"])
    wire = body.get("wire")
    prefix = f"[cmd:{effect.command_id}] "
    if (
        row["kind"] != "send"
        or row["member"] != effect.member_id
        or "replyTo" not in body
        or body["replyTo"] is not None
        or not isinstance(wire, str)
        or not wire.startswith(prefix)
        or _sha(wire[len(prefix) :]) != effect.data_digest
    ):
        return HistoricalSendResult("conflict")
    if row["state"] != "confirmed":
        return HistoricalSendResult("no_proof")
    detail = _row_json(row["detail"])
    sequence = detail.get("sequence")
    if (
        detail.get("member") != effect.member_id
        or type(sequence) is not int
        or not 1 <= sequence <= 2**53 - 1
        or type(row["created"]) is not int
        or row["created"] <= 0
    ):
        return HistoricalSendResult("conflict")
    intents = db.execute(
        """SELECT n, at, payload FROM events WHERE n > ?
        AND event='local:send_intent' AND json_extract(payload,'$.id')=? LIMIT 2""",
        (anchor.after_event, effect.command_id),
    ).fetchall()
    if not intents:
        return HistoricalSendResult("no_proof")
    intent = intents[0]
    if (
        len(intents) != 1
        or _row_json(intent["payload"]).get("member") != effect.member_id
        or type(intent["at"]) is not int
        or intent["at"] < row["created"]
    ):
        return HistoricalSendResult("conflict")
    events = db.execute(
        """SELECT n, at, event, payload FROM events
        WHERE n > ? AND event IN ('group:message','group:replay','group:receipt')
        AND json_extract(payload,'$.commandId') = ? LIMIT 17""",
        (anchor.after_event, effect.command_id),
    ).fetchall()
    if len(events) > 16:
        return HistoricalSendResult("conflict")
    kinds: set[str] = set()
    for event in events:
        p = _row_json(event["payload"])
        if event["event"] == "group:replay":
            # Replay alone is outside this evidence contract.
            continue
        if (
            event["n"] <= intent["n"]
            or type(event["at"]) is not int
            or event["at"] < intent["at"]
        ):
            return HistoricalSendResult("conflict")
        if event["event"] == "group:message":
            if (
                p.get("groupId") != anchor.seat.room_id
                or p.get("memberId") != effect.member_id
                or type(p.get("sequence")) is not int
                or p["sequence"] != sequence
                or p.get("replyTo") is not None
            ):
                return HistoricalSendResult("conflict")
            if p.get("text") == wire:
                kinds.add("own_echo")
            # The pinned client may redact sensitive strings. A censored echo is
            # not positive proof, nor is there sufficient data to infer a conflict.
            elif not (
                isinstance(p.get("text"), str)
                and any(
                    token in p["text"]
                    for token in ("[redacted invite]", "[redacted resume credential]")
                )
            ):
                return HistoricalSendResult("conflict")
        elif (
            p.get("found") is True
            and type(p.get("sequence")) is int
            and p.get("sequence") == sequence
            and detail.get("reconciled") is True
        ):
            receipts = db.execute(
                """SELECT * FROM commands WHERE kind='receipt'
                AND json_extract(body,'$.target')=? LIMIT 3""",
                (effect.command_id,),
            ).fetchall()
            matches = [
                r
                for r in receipts
                if r["state"] == "confirmed"
                and r["member"] == effect.member_id
                and type(r["created"]) is int
                and row["created"] <= r["created"] <= event["at"]
                and _row_json(r["detail"]).get("found") is True
            ]
            if len(matches) == 1:
                kinds.add("durable_lookup")
            elif receipts:
                return HistoricalSendResult("conflict")
        elif p.get("found") is False:
            # Historical not-found does not prove absence of an effect.
            continue
        else:
            return HistoricalSendResult("conflict")
    if kinds:
        return HistoricalSendResult(
            "corroborated",
            "own_echo" if "own_echo" in kinds else "durable_lookup",
            sequence,
            _sha(wire),
        )
    return HistoricalSendResult("no_proof")


def resolve_historical_send(
    anchor: HistoricalSendAnchor,
    *,
    load_execution: Callable[[str], dict | None],
) -> HistoricalSendResult:
    """Read one trusted native projection and one originally pinned journal.

    The caller supplies a trusted CAPT projection reader, never peer-supplied
    dictionaries. This function has no runtime writes, queue, or settlement.
    """
    try:
        state = anchor.state
        request = _row_json(anchor.request_json)
        if (
            RoomEffect.from_request(request, anchor.seat) != anchor.effect
            or request["operationFingerprint"] != anchor.fingerprint
            or ToolBroker.execution_id(request["idempotencyKey"]) != anchor.execution_id
        ):
            return HistoricalSendResult("conflict")
        if (
            _identity(state, directory=True) != anchor.directory_identity
            or _identity(state / "transport.sqlite") != anchor.journal_identity
        ):
            return HistoricalSendResult("conflict")
        _config_matches(state, anchor.seat)
        execution = load_execution(
            ToolExecutionAggregate.stream_id(anchor.execution_id)
        )
        if execution is None:
            return HistoricalSendResult("no_proof")
        require("ToolExecution", execution)
        if (
            execution["toolExecutionId"] != anchor.execution_id
            or execution["operatorId"] != anchor.operator_id
            or execution["sessionId"] != anchor.effect.session_id
            or execution["operationFingerprint"] != anchor.fingerprint
            or execution["operation"] != SEND
            or execution["toolId"] != TOOL
            or execution["backendId"] != "local"
        ):
            return HistoricalSendResult("conflict")
        if execution["settlementStatus"] == "settled":
            return HistoricalSendResult("already_settled")
        if (
            execution["dispatchBoundary"] == "not_started"
            or execution.get("reservationId") is None
        ):
            return HistoricalSendResult("no_proof")
        try:
            fence = _read_file(
                state / "capt-fixture-current-effect", private=True, limit=64
            )
        except FileNotFoundError:
            return HistoricalSendResult("no_proof")
        if fence != anchor.execution_id.encode("ascii"):
            return HistoricalSendResult("conflict")
        with _journal(state) as db:
            result = _historical_send(db, anchor)
        if (
            _identity(state, directory=True) != anchor.directory_identity
            or _identity(state / "transport.sqlite") != anchor.journal_identity
        ):
            return HistoricalSendResult("conflict")
        return result
    except (
        OSError,
        ValueError,
        TypeError,
        sqlite3.Error,
        AuthorityViolation,
        ContractViolation,
        KeyError,
        ClawRouletteError,
    ):
        return HistoricalSendResult("conflict")
