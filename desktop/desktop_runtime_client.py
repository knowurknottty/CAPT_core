#!/usr/bin/env python3.12
"""CAPT Desktop Runtime M0 — operator client (desktop side, untrusted).

The desktop is an UNTRUSTED operator surface. It connects to the local CAPT
runtime service over an authenticated Unix-domain socket and issues *read*
queries. It never writes to the CAPT ledger and never promotes driver output
to authoritative state. All projections below are derived read models built
from authoritative runtime data; none duplicate CAPT authority.

This module is framework-agnostic so it can be driven headless by the
acceptance harness and by the Tk GUI view.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from capt_runtime.timestamps import datetime_to_nanos, parse_rfc3339_nanos
import socket
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from capt_runtime.store import EventStore  # only for local read-model typing; client uses IPC

from .capt_runtime_service import (  # local import to share demo stream ids
    DEMO_MISSION_ID,
    DEMO_TASK_ID,
    DEMO_DRIVER_RUN_ID,
    DEMO_GRANT_ID,
    DEMO_LEASE_ID,
    DEMO_CLAIM_ID,
)


class RuntimeClientError(RuntimeError):
    pass


class RuntimeClient:
    """Authenticated local IPC client to the CAPT runtime service."""

    def __init__(self, sock_path: str, token_file: str, connect_timeout: float = 5.0, command_timeout: Optional[float] = None) -> None:
        self.sock_path = str(sock_path)
        self.token_file = str(token_file)
        self.connect_timeout = connect_timeout
        # Command responses may take minutes (model drivers). The connect
        # timeout must not be reused as a recv timeout for commands.
        self.command_timeout = command_timeout
        self._sock: Optional[socket.socket] = None
        self.operator_id: Optional[str] = None
        self.session_id: Optional[str] = None

    # -- connection lifecycle ---------------------------------------------

    def connect(self) -> Dict[str, Any]:
        token = Path(self.token_file).read_text().strip()
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(self.connect_timeout)
        s.connect(self.sock_path)
        self._send(s, {"token": token})
        auth_resp = self._recv(s)
        if not auth_resp.get("ok"):
            s.close()
            raise RuntimeClientError("authentication failed: %s" % auth_resp.get("error"))
        # Capture the operator/session identity bound to this connection.
        self.operator_id = auth_resp.get("operatorId")
        self.session_id = auth_resp.get("sessionId")
        # After authentication, command responses may take minutes (model
        # drivers). Do not reuse the short connect timeout for them.
        s.settimeout(self.command_timeout)
        self._sock = s
        return self.identity()

    def disconnect(self) -> None:
        if self._sock is not None:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None

    @property
    def connected(self) -> bool:
        return self._sock is not None

    # -- query API (read-only) ---------------------------------------------

    def identity(self) -> Dict[str, Any]:
        return self._query({"op": "identity"})["result"]

    def capabilities(self) -> Dict[str, Any]:
        return self._query({"op": "capabilities"})["result"]

    def list_aggregates(self) -> List[Dict[str, Any]]:
        return self._query({"op": "list_aggregates"})["result"]

    def get_state(self, stream_id: str) -> Dict[str, Any]:
        return self._query({"op": "get_state", "streamId": stream_id})["result"]

    def get_stream_events(self, stream_id: str) -> List[Dict[str, Any]]:
        return self._query({"op": "get_stream_events", "streamId": stream_id})["result"]

    def event_timeline(self, after: int = 0) -> List[Dict[str, Any]]:
        return self._query({"op": "event_timeline", "after": after})["result"]

    def claimguard_disposition(self, statement: str, claim_id: Optional[str] = None) -> Dict[str, Any]:
        request = {"op": "claimguard", "statement": statement}
        if claim_id is not None:
            request["claimId"] = claim_id
        return self._query(request)["result"]

    def verification(self, claim_id: Optional[str] = None) -> Dict[str, Any]:
        request = {"op": "verification"}
        if claim_id is not None:
            request["claimId"] = claim_id
        return self._query(request)["result"]

    # -- command API (governed operator actions, M1) ----------------------

    def command(self, op: str, payload: Dict[str, Any], idempotency_key: Optional[str] = None) -> Dict[str, Any]:
        """Issue a governed operator command to the runtime.

        The command envelope is bound to the authenticated connection's
        operatorId and sessionId. The desktop cannot claim a different
        operator or session — the runtime rejects such attempts as
        unauthorized. Returns the classified command receipt.
        """
        if self.operator_id is None or self.session_id is None:
            raise RuntimeClientError("not authenticated")
        import hashlib
        payload_seed = op + json.dumps(payload, sort_keys=True)
        if idempotency_key is None:
            # Preserve the legacy deterministic identity for callers that do
            # not provide an explicit retry/idempotency key.
            command_id = "cmd-" + hashlib.sha256(payload_seed.encode()).hexdigest()[:16]
            idek = command_id + "-idem"
        else:
            # A distinct explicit idempotency key represents a distinct
            # command attempt. Bind command identity to that key so retrying
            # the same op+payload cannot reuse event identities in the ledger.
            idek = idempotency_key
            command_id = "cmd-" + hashlib.sha256(
                (payload_seed + "\n" + idek).encode()
            ).hexdigest()[:16]
        envelope = {
            "commandId": command_id,
            "operatorId": self.operator_id,
            "sessionId": self.session_id,
            "schemaVersion": "1.0.0",
            "correlationId": "corr-" + uuid.uuid4().hex,
            "idempotencyKey": idek,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "op": op,
            "payload": payload,
        }
        if self._sock is None:
            raise RuntimeClientError("not connected")
        self._send(self._sock, {"op": "command", "command": envelope})
        return self._recv(self._sock)

    # -- framed transport --------------------------------------------------

    @staticmethod
    def _send(sock: socket.socket, payload: Dict[str, Any]) -> None:
        from capt_runtime.ipc_framing import FrameProtocolError, send_json
        try:
            send_json(sock, payload)
        except (FrameProtocolError, ValueError) as exc:
            raise RuntimeClientError(f"IPC send error: {exc}") from exc

    @staticmethod
    def _recv(sock: socket.socket) -> Dict[str, Any]:
        from capt_runtime.ipc_framing import FrameProtocolError, recv_json
        try:
            message = recv_json(sock)
        except (FrameProtocolError, ValueError) as exc:
            raise RuntimeClientError(f"IPC protocol error: {exc}") from exc
        if message is None:
            raise RuntimeClientError("connection closed by runtime")
        return message

    def _query(self, request: Dict[str, Any]) -> Dict[str, Any]:
        if self._sock is None:
            raise RuntimeClientError("not connected")
        self._send(self._sock, request)
        resp = self._recv(self._sock)
        if not resp.get("ok"):
            raise RuntimeClientError(resp.get("error", "unknown error"))
        return resp


# --------------------------------------------------------------------------
# Projections (read models derived from authoritative runtime state)
# --------------------------------------------------------------------------

def project_mission_view(client: RuntimeClient, mission_id: str = DEMO_MISSION_ID) -> Dict[str, Any]:
    """Build the full M0 vertical-slice view from authoritative runtime data.

    Returns a read model containing MissionSpec, TaskGraph, DriverRun,
    capability scopes, event timeline, evidence, verification result, and
    ClaimGuard disposition. Every field is sourced from the runtime service;
    nothing here is authoritative CAPT state — it is a projection.
    """
    mission_state = client.get_state("mission-" + mission_id)
    task_state = client.get_state("task-" + DEMO_TASK_ID)
    driver_run_state = client.get_state("driverrun-" + DEMO_DRIVER_RUN_ID)
    grant_state = client.get_state("capability-" + DEMO_GRANT_ID)
    # The lease is part of the grant aggregate state (CAPT stores leases under
    # the grant stream). No separate lease stream exists.
    lease_state = grant_state.get("lease") if grant_state else None
    claim_state = client.get_state("claim-" + DEMO_CLAIM_ID)

    mission_events = client.get_stream_events("mission-" + mission_id)
    timeline = client.event_timeline()

    # ClaimGuard disposition is computed by the runtime (read-only), not stored
    # as a desktop decision.
    claimguard = client.claimguard_disposition(
        claim_state.get("statement", "Repository inspected in read-only mode.")
        if claim_state else "Repository inspected in read-only mode."
    )

    return {
        "missionSpec": mission_state,
        "taskGraph": task_state,
        "driverRun": driver_run_state,
        "capabilityScopes": {
            "grant": grant_state,
            "lease": lease_state,
        },
        "eventTimeline": timeline,
        "missionEvents": mission_events,
        "claim": claim_state,
        "claimGuardDisposition": claimguard,
        "evidence": project_evidence(client, mission_id),
        "verification": client.verification(claim_state.get("claimId") if claim_state else None),
    }


def _extract_evidence(mission_events: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    out = []
    for env in mission_events:
        payload = env.get("payload", {})
        if payload.get("eventType") == "EvidenceRecorded":
            out.append(payload.get("evidence", {}))
    return out


# --------------------------------------------------------------------------
# M1 projections (governed operator actions read models)
# --------------------------------------------------------------------------

def _derive_approval_expiry(state: Dict[str, Any]) -> Dict[str, Any]:
    """Derive the expiry view of one approval row, tri-state.

    Mirrors RuntimeService._derive_expiry: ``expired`` is True only when
    the window is PROVEN past, False only when PROVEN still open, and None
    when the expiry is unknown (no expiresAt, or unparseable). Unknown is
    never collapsed to False — a missing timestamp must not read as
    "still awaiting". The raw (untruncated) delta decides the boolean, so
    a future expiry <1s does not read as expired. Deltas are
    nanosecond-exact integers (see ``capt_runtime.timestamps``), so a
    sub-microsecond future deadline does not read as expired.
    """
    expires_at = state.get("expiresAt")
    if not expires_at:
        return {"expiresAt": None, "expired": None, "expiresInSeconds": None}
    when_ns = parse_rfc3339_nanos(expires_at)
    if when_ns is None:
        return {"expiresAt": expires_at, "expired": None,
                "expiresInSeconds": None, "expiryUnparseable": True}
    # Nanosecond-exact delta (see _derive_expiry): a sub-microsecond
    # future deadline does not read as expired.
    raw_delta = (when_ns - datetime_to_nanos(datetime.now(timezone.utc))) / 1e9
    return {"expiresAt": expires_at, "expired": raw_delta <= 0,
            "expiresInSeconds": int(raw_delta)}


def _annotate_approval(state: Dict[str, Any]) -> Dict[str, Any]:
    """Copy one approval row and add the derived actionability fields.

    Stored fields are preserved verbatim; the derivation adds ``expired``
    (tri-state), ``expiresInSeconds``, ``awaitingDecision``,
    ``awaitingConsumption``, ``derivedStale``, and ``actionable``.
    Actionable requires PROVEN unexpired (``expired is False``) on a
    requested/approved row; derivedStale requires PROVEN expired on a
    requested/approved row. Unknown-expiry rows are not actionable, not
    stale, and stay visible in the full listing.
    """
    out = dict(state)
    expiry = _derive_approval_expiry(state)
    out.update(expiry)
    expired = expiry["expired"]
    stored = state.get("state")
    out["awaitingDecision"] = stored == "requested" and expired is False
    out["awaitingConsumption"] = stored == "approved" and expired is False
    out["derivedStale"] = expired is True and stored in ("requested", "approved")
    out["actionable"] = bool(out["awaitingDecision"] or out["awaitingConsumption"])
    return out


def project_approval_queue(client: RuntimeClient) -> List[Dict[str, Any]]:
    """Return the annotated approval listing from authoritative runtime data.

    The queue is the FULL annotated listing (history preserved): every
    human_approval row is returned with its derived fields, EXCEPT rows
    that are expired-awaiting (derivedStale) — those are stale, not
    pending, and are excluded from the operator's queue. Actionability is
    a derived flag on each row, not a membership filter: terminal rows
    (consumed/denied) and unknown-expiry rows stay visible but read
    ``actionable`` False. Use project_actionable_approvals() for the
    actionable subset only.
    """
    out = []
    for agg in client.list_aggregates():
        if agg["kind"] != "human_approval":
            continue
        st = client.get_state(agg["streamId"])
        if not st:
            continue
        annotated = _annotate_approval(st)
        if annotated["derivedStale"]:
            continue
        out.append(annotated)
    return out


def project_actionable_approvals(client: RuntimeClient) -> List[Dict[str, Any]]:
    """Return only the actionable approvals: requested/approved rows whose
    window is PROVEN still open (expired is False). Unknown-expiry and
    terminal rows are never actionable."""
    return [a for a in project_approval_queue(client) if a.get("actionable")]


def project_cancellation_state(client: RuntimeClient, target_id: str, kind: str) -> Optional[Dict[str, Any]]:
    """Return the authoritative cancellation/terminal state of a task or run."""
    st = client.get_state(kind + "-" + target_id)
    if not st:
        return None
    return {
        "targetId": target_id,
        "kind": kind,
        "state": st.get("state"),
        "reconciliationStatus": st.get("reconciliationStatus"),
    }


def project_authoritative_state(client: RuntimeClient) -> Dict[str, Any]:
    """Reconstruct the full authoritative desktop view from runtime state.

    Deterministic: built only from authoritative aggregates and the event
    timeline. Handles duplicate/out-of-order delivery safely because it reads
    final aggregate snapshots (idempotent) rather than replaying events.
    """
    aggregates = client.list_aggregates()
    missions, tasks, approvals, driver_runs, claims = [], [], [], [], []
    capabilities, artifact_promotions, cohorts, replay_forks = [], [], [], []
    for agg in aggregates:
        st = client.get_state(agg["streamId"])
        if st is None:
            continue
        if agg["kind"] == "mission":
            missions.append(st)
        elif agg["kind"] == "task":
            tasks.append(st)
        elif agg["kind"] == "human_approval":
            approvals.append(st)
        elif agg["kind"] == "driverrun":
            driver_runs.append(st)
        elif agg["kind"] == "claim":
            claims.append(st)
        elif agg["kind"] == "capability":
            capabilities.append(st)
        elif agg["kind"] == "artifact_promotion":
            artifact_promotions.append(st)
        elif agg["kind"] == "cohort":
            cohorts.append(st)
        elif agg["kind"] == "replay_fork":
            replay_forks.append(st)
    # Verification is claim-owned: a global scalar would hide coexistence of
    # accepted and contradicted claims. Preserve every committed claim result;
    # only claims without one expose their explicitly advisory fallback.
    verifications = {
        claim["claimId"]: client.verification(claim["claimId"])
        for claim in claims if claim.get("claimId")
    }
    return {
        "missions": missions,
        "tasks": tasks,
        "approvals": approvals,
        "driverRuns": driver_runs,
        "claims": claims,
        "capabilities": capabilities,
        "artifactPromotions": artifact_promotions,
        "cohorts": cohorts,
        "replayForks": replay_forks,
        "eventTimeline": client.event_timeline(),
        "verificationsByClaim": verifications,
        "identity": client.identity(),
    }


def project_mission_spec(client: RuntimeClient, mission_id: str) -> Optional[Dict[str, Any]]:
    """Return the authoritative MissionSpec (mission aggregate state)."""
    return client.get_state("mission-" + mission_id)


def project_task_graph(client: RuntimeClient, task_id: str) -> Optional[Dict[str, Any]]:
    """Return the authoritative TaskGraph (task aggregate state)."""
    return client.get_state("task-" + task_id)


def project_driver_run(client: RuntimeClient, driver_run_id: str) -> Optional[Dict[str, Any]]:
    """Return the authoritative DriverRun state."""
    return client.get_state("driverrun-" + driver_run_id)


def project_evidence(client: RuntimeClient, mission_id: str) -> List[Dict[str, Any]]:
    """Return evidence attached to claims for a mission.

    EvidenceRecorded is authoritative on the claim stream, not the mission
    stream; this projection deliberately follows that ownership boundary.
    """
    evidence: List[Dict[str, Any]] = []
    for aggregate in client.list_aggregates():
        if aggregate["kind"] != "claim":
            continue
        state = client.get_state(aggregate["streamId"])
        if not state or state.get("missionId") != mission_id:
            continue
        evidence.extend(_extract_evidence(client.get_stream_events(aggregate["streamId"])))
    return evidence


def project_claimguard(client: RuntimeClient, statement: str) -> Dict[str, Any]:
    """Return the runtime-computed ClaimGuard disposition (read-only)."""
    return client.claimguard_disposition(statement)
