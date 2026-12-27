"""Offline R0 authority integration using the production RuntimeService/EventStore."""
from __future__ import annotations

from datetime import datetime, timezone
import base64
import os

import pytest

from capt_runtime import commands
from capt_runtime.aggregates import CapabilityAggregate, HumanApprovalAggregate
from capt_runtime.errors import AuthorityViolation
from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.manifest_probe_authority import (
    CAPABILITY, OPERATION, SCOPE, commitment, manifest_bytes,
)
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_route_probe import sources
from test_human_approval_capability_binding import intent, meta, policy, grant, grant_meta

COMMIT = "a" * 40
ISSUED = int(datetime(2026, 9, 28, 3, 0, 20, tzinfo=timezone.utc).timestamp())
EXPIRES = int(datetime(2026, 9, 29, 3, 0, 0, tzinfo=timezone.utc).timestamp())


@pytest.fixture(autouse=True)
def isolated_state_key(monkeypatch):
    # Scratch ledgers must not use the operator's installation keychain.
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(os.urandom(32)).decode())


def fixture(store, raw_sources=None, model_key="FIX", provider_name="Fixture",
            precision="fp8", code_commit=COMMIT, namespace="",
            account_identity="offline-fixture-account", max_open=96,
            accepted_model_names=None, deadline_ceiling_seconds=10800):
    c, p, s = sources() if raw_sources is None else raw_sources
    plan = compile_probe_plan(
        call_bytes=c, prompt_bytes=p, settings_bytes=s,
        expected_call_hash=digest(c), expected_prompt_hash=digest(p),
        expected_settings_hash=digest(s), model_key=model_key, provider_name=provider_name,
        expected_precision=precision, accepted_model_names=accepted_model_names,
        deadline_ceiling_seconds=deadline_ceiling_seconds,
    )
    scope = dict(SCOPE)
    inputs = dict(call_bytes=c, prompt_bytes=p, settings_bytes=s, model_key=model_key,
                  provider_name=provider_name, expected_precision=precision, running_commit=code_commit,
                  manifest_id="r0-fixture"+namespace, credential_identity="offline-fixture-key-id",
                  account_identity=account_identity, expires_at_epoch=EXPIRES,
                  max_open=max_open, expected_actor_id="exec-cvw", now_epoch=ISSUED,
                  **({"accepted_model_names":accepted_model_names} if accepted_model_names is not None else {}),
                  **({"deadline_ceiling_seconds":deadline_ceiling_seconds} if deadline_ceiling_seconds != 10800 else {}))
    raw = manifest_bytes(
        plan, manifest_id=inputs["manifest_id"], code_commit=code_commit,
        credential_identity=inputs["credential_identity"],
        account_identity=inputs["account_identity"],
        expires_at_epoch=EXPIRES, max_open=max_open,
    )
    inputs["manifest_raw"] = raw
    bindings = [commitment(raw, inputs["manifest_id"])]
    conditions = [{"kind": "requires_approval", "approverRole": "human_operator"},
                  {"kind": "no_network"}]
    i = intent()
    i.update(scope=scope, requestedCapability=CAPABILITY, operations=[OPERATION],
             capabilityConditions=conditions, capabilityMaxUses=99,
             externalCommitments=bindings, resource="manhattan.r0.offline",
             operation="ManhattanOfflineR0")
    pd = policy()
    pd.update(requestedScope=scope, requestedOperations=[OPERATION],
              conditions=conditions, externalCommitments=bindings)
    g = grant()
    g.update(scope=scope, capabilityId=CAPABILITY, operations=[OPERATION],
             conditions=conditions, maxUses=99, externalCommitments=bindings,
             validFrom=g["issuedAt"])
    if namespace:
        for obj in (i, pd, g):
            for field in ("missionId", "taskId", "requestId", "approvalRequestId",
                          "policyDecisionId", "grantId", "correlationId"):
                if field in obj:
                    obj[field] += namespace
    svc = RuntimeService(store)
    svc.create_mission_with_approval(i, meta("create-r0"+namespace, "human", "captain"))
    svc.submit_human_approval_decision({
        "schemaVersion": "1.0.0", "requestId": i["requestId"],
        "decision": "approve", "operatorId": "captain",
        "decidedAt": "2026-09-28T03:00:05Z", "note": "Synthetic offline R0 fixture.",
        "idempotencyKey": "r0-decision-1"+namespace, "correlationId": i["correlationId"],
        "sessionId": "session-r0",
    }, meta("decide-r0"+namespace, "human", "captain"), now="2026-09-28T03:00:05Z")
    svc.evaluate_policy(pd, meta("policy-r0"+namespace, "governance_kernel", "gov-1"))
    return svc, i["requestId"], g, inputs


def issue(svc, request, g, inputs, name="grant-r0"):
    metadata = grant_meta(name, g, "approval-to-r0")
    metadata["operationFingerprint"] = commands.fingerprint(
        "issue_grant_from_human_approval", {"requestId":request,"grant":g,"useId":"approval-to-r0"})
    return svc.issue_offline_probe_grant(
        request, g, metadata, use_id="approval-to-r0",
        **inputs,
    )


def test_durable_exact_grant_restart_and_replay(tmp_path):
    path = str(tmp_path / "ledger.db")
    store = EventStore(path)
    svc, request, g, inputs = fixture(store)
    result = issue(svc, request, g, inputs)
    assert result["approvalState"] == "consumed"
    assert result["grantState"] == "granted"
    stream = CapabilityAggregate.stream_id(g["grantId"])
    state = store.require_state(stream)
    assert state["lease"] is None
    assert state["reservations"] == []
    assert state["externalCommitments"] == [commitment(inputs["manifest_raw"], "r0-fixture")]
    head = store.head_sequence()
    store.close()
    store = EventStore(path)
    try:
        replayed = full_replay(store)
        assert replayed.aggregates[stream] == state == store.require_state(stream)
        approval_stream = HumanApprovalAggregate.stream_id(request)
        assert replayed.aggregates[approval_stream] == store.require_state(approval_stream)
        assert issue(RuntimeService(store), request, g, inputs)["status"] == "idempotent"
        assert store.head_sequence() == head
        with pytest.raises(AuthorityViolation, match="HUMAN_APPROVAL_NOT_APPROVED"):
            issue(RuntimeService(store), request, g, inputs, name="second-grant-r0")
    finally:
        store.close()


@pytest.mark.parametrize("change, error", [
    ({"running_commit": "b" * 40}, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"),
    ({"credential_identity": "other-key-id"}, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"),
    ({"account_identity": "other-account-id"}, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"),
    ({"max_open": 95}, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"),
    ({"expires_at_epoch": EXPIRES + 1}, "R0_MANIFEST_SOURCE_OR_CONTEXT_MISMATCH"),
    ({"now_epoch": EXPIRES}, "R0_EXPIRED"),
    ({"expected_actor_id": "other-execution"}, "R0_EXECUTION_SUBJECT"),
])
def test_context_mismatch_never_consumes_approval(change, error):
    with_store = EventStore(":memory:")
    try:
        svc, request, g, inputs = fixture(with_store)
        head = with_store.head_sequence()
        with pytest.raises(ManifestDenied, match=error):
            issue(svc, request, g, inputs | change)
        assert with_store.head_sequence() == head
        assert with_store.require_state(HumanApprovalAggregate.stream_id(request))["state"] == "approved"
        assert with_store.load_state(CapabilityAggregate.stream_id(g["grantId"])) is None
    finally:
        with_store.close()


@pytest.mark.parametrize("field", ["manifest_raw", "call_bytes", "prompt_bytes", "settings_bytes"])
def test_byte_mutation_never_consumes_approval(field):
    store = EventStore(":memory:")
    try:
        svc, request, g, inputs = fixture(store)
        head = store.head_sequence()
        # Trailing whitespace retains JSON/CSV meaning where allowed, but not its digest.
        inputs[field] += b" "
        with pytest.raises(ManifestDenied):
            issue(svc, request, g, inputs)
        assert store.head_sequence() == head
    finally:
        store.close()


def test_generic_scope_cannot_be_used_as_offline_r0():
    store = EventStore(":memory:")
    try:
        svc, request, g, inputs = fixture(store)
        head = store.head_sequence()
        g["scope"] = {"kind": "network", "hosts": ["openrouter.ai"]}
        with pytest.raises(ManifestDenied, match="R0_SCOPE"):
            issue(svc, request, g, inputs)
        assert store.head_sequence() == head
    finally:
        store.close()


def test_competing_approval_consumption_separate_connections(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier
    from capt_runtime.errors import ConcurrencyConflict

    path = str(tmp_path / "ledger.db")
    first = EventStore(path)
    _, request, g, inputs = fixture(first)
    second = EventStore(path)
    barrier = Barrier(2)

    def run(store, name):
        barrier.wait(timeout=5)
        try:
            return issue(RuntimeService(store), request, g, inputs, name)["status"]
        except (AuthorityViolation, ConcurrencyConflict):
            return "denied"

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            a = pool.submit(run, first, "race-r0-a")
            b = pool.submit(run, second, "race-r0-b")
            assert sorted([a.result(timeout=10), b.result(timeout=10)]) == ["applied", "denied"]
        events = first.read_events()
        assert sum(e["eventType"] == "HumanApprovalConsumedForCapability" for e in events) == 1
        assert sum(e["eventType"] == "CapabilityGranted" for e in events) == 1
        assert first.verify_chain()
        assert full_replay(first).aggregates[CapabilityAggregate.stream_id(g["grantId"])] == first.require_state(CapabilityAggregate.stream_id(g["grantId"]))
    finally:
        second.close()
        first.close()
