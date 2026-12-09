"""Opt-in, loopback-fixture-only ClawRoulette ToolBroker contract.

The generic registry does not enable this adapter. A local fixture must bind
one trusted seat and register it; there is no IPC/remote/UI entrypoint. Never
synthesize a target-local WorldReceipt for a remote room effect.
"""

from __future__ import annotations

import json
import re
from contextlib import AbstractContextManager
from dataclasses import dataclass
from typing import Callable, Protocol
from urllib.parse import urlsplit

from capt_runtime.aggregates.capability import CapabilityAggregate
from capt_runtime.aggregates.human_approval import HumanApprovalAggregate
from capt_runtime.aggregates.tool_execution import ToolExecutionAggregate
from capt_runtime.contracts import digest
from capt_runtime.errors import AuthorityViolation
from capt_runtime.services import RuntimeService
from capt_runtime.tool_broker import (
    TOOL_REQUEST_COMMITMENT_KIND, ToolBroker, tool_request_fingerprint,
)
from capt_runtime.tools.registry import ToolRegistry

TOOL = "clawroulette.fixture"
CAPABILITY = "cap.clawroulette.fixture-effect"
JOIN, SEND = "clawroulette.join", "clawroulette.send"
OPS = (JOIN, SEND)
_SCOPE = {"kind": "tool", "toolIds": [TOOL]}
_ID = re.compile(r"[A-Za-z][A-Za-z0-9_-]{0,63}")
_COMMAND = re.compile(r"capt-[a-z0-9][a-z0-9_-]{0,57}")
_UUID = re.compile(r"[a-f0-9]{8}-[a-f0-9]{4}-4[a-f0-9]{3}-[89ab][a-f0-9]{3}-[a-f0-9]{12}")
_DIGEST = re.compile(r"sha256:[a-f0-9]{64}")
DESCRIPTOR = {
    "schemaVersion": "1.0.0", "toolId": TOOL,
    "displayName": "ClawRoulette v3 fixture council",
    "family": "collaboration", "operations": list(OPS),
    "requiredCapabilities": list(OPS),
    "operationEffects": [{"operation": op, "effectClass": "durable_remote"} for op in OPS],
    "terminalBackends": ["local"], "platforms": ["macos", "linux"],
    "supportsTimeout": True, "supportsCancellation": False,
    "idempotencySupport": "reconcile_before_retry",
    "artifactOutputs": ["transport_state", "confirmation"],
}


@dataclass(frozen=True)
class FixtureSeat:
    seat_id: str
    room_id: str
    host_member_id: str
    endpoint: str
    config_digest: str

    def __post_init__(self) -> None:
        if not (_ID.fullmatch(self.seat_id) and _UUID.fullmatch(self.room_id)
                and _UUID.fullmatch(self.host_member_id) and _DIGEST.fullmatch(self.config_digest)):
            raise ValueError("invalid fixture seat configuration")
        url = urlsplit(self.endpoint)
        host = url.hostname
        canonical_host = "[::1]" if host == "::1" else host
        if (url.scheme != "ws" or host not in {"127.0.0.1", "::1"} or not url.port
                or self.endpoint != f"ws://{canonical_host}:{url.port}/v3"):
            raise ValueError("fixture mutation requires a literal loopback v3 endpoint")

    @property
    def target(self) -> str:
        return "clawroulette:seat:" + digest({
            "seat": self.seat_id, "room": self.room_id, "host": self.host_member_id,
            "endpoint": self.endpoint, "config": self.config_digest,
        })


@dataclass(frozen=True)
class RoomEffect:
    operation: str
    command_id: str
    data_digest: str
    session_id: str
    member_id: str
    # The fixture slice cannot reply, resume, invite, create, close, or send on
    # any other seat. Expose them only via separate future approvals/contracts.

    @classmethod
    def from_request(cls, request: dict, seat: FixtureSeat) -> RoomEffect:
        operation = request.get("operation")
        if (operation not in OPS or request.get("toolId") != TOOL
                or request.get("backendId") != "local" or request.get("targetIdentity") != seat.target
                or request.get("filesystemScope") is not None or request.get("consequential") is not True
                or request.get("replayPolicy") != "never"
                or request.get("operationFingerprint") != tool_request_fingerprint(request)):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_REQUEST_BINDING_MISMATCH")
        inputs = request.get("arguments")
        names = {"command_id", "data_digest", "session_id", "member_id"}
        if (not isinstance(inputs, list) or len(inputs) != len(names)
                or any(not isinstance(x, dict) or x.get("kind") != "string"
                       or not isinstance(x.get("name"), str)
                       or not isinstance(x.get("value"), str) for x in inputs)):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_ARGUMENTS_INVALID")
        args = {x["name"]: x["value"] for x in inputs}
        if (set(args) != names or not _COMMAND.fullmatch(args["command_id"])
                or not _DIGEST.fullmatch(args["data_digest"])
                or not _ID.fullmatch(args["session_id"])
                or (operation == JOIN and args["member_id"] != "unassigned")
                or (operation == SEND and not _UUID.fullmatch(args["member_id"]))):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_ARGUMENTS_INVALID")
        return cls(operation, **args)


class FixtureTransport(Protocol):
    seat: FixtureSeat

    def check(self, effect: RoomEffect) -> None: ...
    def lock(self) -> AbstractContextManager: ...
    def pending_execution(self) -> str | None: ...
    def bind_execution(self, execution_id: str) -> None: ...
    def enqueue(self, effect: RoomEffect) -> None: ...
    def confirmation(self, effect: RoomEffect) -> tuple[str, dict | None]: ...


class ClawRouletteFixtureAdapter:
    """No autonomous event consumer, recovery dispatch, or default tool registration."""

    adapter_id = "clawroulette-r3-loopback-fixture-v1"
    supports_reconciliation = False  # No automatic reconciliation or re-dispatch.

    def __init__(self, runtime: RuntimeService, transport: FixtureTransport, *,
                 now: Callable[[], str]) -> None:
        self._runtime = runtime
        self._transport = transport
        self._now = now

    def _require_authority(self, request: dict, effect: RoomEffect, *, reserved: bool) -> None:
        runtime, now = self._runtime, self._now()
        grant_id, lease_id = request.get("grantId"), request.get("leaseId")
        if not grant_id or not lease_id:
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_APPROVAL_AND_LEASE_REQUIRED")
        runtime.check_lease(grant_id, lease_id, effect.operation, _SCOPE, now)
        store = runtime.store
        grant = store.require_state(CapabilityAggregate.stream_id(grant_id))
        approval_id = grant.get("approvalRequestId")
        binding = [item.get("digest") for item in (grant.get("externalCommitments") or [])
                   if item.get("kind") == TOOL_REQUEST_COMMITMENT_KIND]
        if (not approval_id or grant.get("capabilityId") != CAPABILITY
                or grant.get("subjectActorId") != "tool-broker" or grant.get("maxUses") != 1
                or grant.get("operations") != [effect.operation] or grant.get("scope") != _SCOPE
                or binding != [request["operationFingerprint"]]):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_EXACT_ONE_USE_APPROVAL_REQUIRED")
        lease = grant.get("lease") or {}
        if (lease.get("maxUses") != 1 or lease.get("operations") != [effect.operation]
                or lease.get("scope") != _SCOPE):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_EXACT_LEASE_REQUIRED")
        approval_stream = HumanApprovalAggregate.stream_id(approval_id)
        approval = store.require_state(approval_stream)
        consumptions = [
            event["payload"]["consumption"] for event in store.read_stream(approval_stream)
            if event["payload"]["eventType"] == "HumanApprovalConsumedForCapability"
        ]
        if (approval.get("state") != "consumed" or approval.get("decision") != "approve"
                or not approval.get("operatorId") or now > approval["expiresAt"]
                or approval.get("resource") != self._transport.seat.target
                or approval.get("missionId") != lease.get("missionId")
                or approval.get("taskId") != lease.get("taskId") or len(consumptions) != 1
                or consumptions[0].get("grantId") != grant_id
                or consumptions[0].get("externalCommitments") != grant["externalCommitments"]):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_APPROVAL_CAUSAL_LINK_REQUIRED")
        execution_id = ToolBroker.execution_id(request["idempotencyKey"])
        execution = store.require_state(ToolExecutionAggregate.stream_id(execution_id))
        if (execution["operatorId"] != approval["operatorId"]
                or execution["sessionId"] != effect.session_id
                or execution["operationFingerprint"] != request["operationFingerprint"]
                or execution.get("grantId") != grant_id or execution.get("leaseId") != lease_id):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_OPERATOR_SESSION_MISMATCH")
        if reserved:
            open_reservations = [row for row in grant["reservations"] if row["state"] == "open"]
            if (execution["state"] != "dispatching" or len(open_reservations) != 1
                    or open_reservations[0]["reservationId"] != execution.get("reservationId")
                    or open_reservations[0]["operationFingerprint"] != request["operationFingerprint"]):
                raise AuthorityViolation("CLAWROULETTE_FIXTURE_OPEN_BROKER_RESERVATION_REQUIRED")
        elif execution["state"] != "prepared":
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_BROKER_PREFLIGHT_REQUIRED")

    def _require_previous_settled(self) -> None:
        previous = self._transport.pending_execution()
        if previous is None:
            return
        state = self._runtime.store.load_state(ToolExecutionAggregate.stream_id(previous))
        if (not state or state["toolId"] != TOOL or state["adapterId"] != self.adapter_id
                or state["state"] != "completed" or state.get("settlementStatus") != "settled"
                or (state.get("result") or {}).get("status") != "succeeded" or not state.get("sideEffectIdentity")):
            raise AuthorityViolation("CLAWROULETTE_FIXTURE_PRIOR_EFFECT_REQUIRES_RECONCILIATION")

    def preflight(self, request: dict) -> None:
        effect = RoomEffect.from_request(request, self._transport.seat)
        self._require_authority(request, effect, reserved=False)
        self._require_previous_settled()
        self._transport.check(effect)

    def _confirmation_matches(self, effect: RoomEffect, proof: object) -> bool:
        if not isinstance(proof, dict):
            return False
        seat = self._transport.seat
        required = {
            "protocol": "recorded-durable-v3", "room_id": seat.room_id,
            "host_member_id": seat.host_member_id, "endpoint": seat.endpoint,
            "seat_id": seat.seat_id, "command_id": effect.command_id,
            "data_digest": effect.data_digest, "network_attested": False,
        }
        if (any(proof.get(key) != value for key, value in required.items())
                or proof.get("network_attested") is not False
                or type(proof.get("sequence")) is not int
                or not 0 <= proof["sequence"] <= 2**53 - 1):
            return False
        fields = set(required) | {"kind", "member_id", "sequence"}
        if effect.operation == JOIN:
            return (set(proof) == fields and proof.get("kind") == "join_and_roster"
                    and isinstance(proof.get("member_id"), str) and _UUID.fullmatch(proof["member_id"]) is not None
                    and proof["member_id"] != seat.host_member_id)
        return (set(proof) == fields | {"reply_to", "wire_sha256"}
                and isinstance(proof.get("kind"), str)
                and proof["kind"] in {"own_echo", "durable_lookup", "durable_replay"}
                and proof.get("reply_to") is None and proof.get("member_id") == effect.member_id
                and proof["sequence"] > 0 and isinstance(proof.get("wire_sha256"), str)
                and re.fullmatch(r"[a-f0-9]{64}", proof["wire_sha256"]) is not None)

    def execute_observed(self, request: dict, observe_effect) -> dict:
        effect = RoomEffect.from_request(request, self._transport.seat)
        with self._transport.lock():
            self._transport.check(effect)
            self._require_previous_settled()
            self._require_authority(request, effect, reserved=True)
            # A durable owner-private per-seat fence is written before the
            # upstream queue call. Another authorization cannot bypass an
            # unresolved prior CAPT execution simply by choosing a new ID.
            self._transport.bind_execution(ToolBroker.execution_id(request["idempotencyKey"]))
            self._transport.enqueue(effect)
            state, proof = self._transport.confirmation(effect)
            if state == "confirmed" and self._confirmation_matches(effect, proof):
                identity = digest(proof)
                observe_effect(identity)
                return {
                    "status": "succeeded", "exitCode": None, "sideEffectIdentity": identity,
                    "output": [
                        {"kind": "string", "name": "transport_state", "value": "confirmed"},
                        {"kind": "string", "name": "confirmation",
                         "value": json.dumps(proof, sort_keys=True, separators=(",", ":"))},
                    ],
                    "error": None,
                }
            if state not in ("queued", "inflight", "unknown"):
                state = "unknown"
            # Even a failed local command may have reached the durable queue.
            # Never make retry possible by projecting negatives as no effect.
            return {
                "status": "indeterminate", "exitCode": None, "sideEffectIdentity": None,
                "output": [{"kind": "string", "name": "transport_state", "value": state}],
                "error": None, "reconciliationReason": "check pinned local transport before any further operation",
            }


def register_local_fixture(registry: ToolRegistry, runtime: RuntimeService,
                           transport: FixtureTransport, *, now: Callable[[], str]) -> None:
    """Explicit isolated composition only; no product registry invokes it."""
    registry.register(DESCRIPTOR, ClawRouletteFixtureAdapter(runtime, transport, now=now), lambda: {
        "schemaVersion": "1.0.0", "toolId": TOOL, "status": "available",
        "checkedAt": now(), "reason": "explicit local loopback fixture adapter",
    })
