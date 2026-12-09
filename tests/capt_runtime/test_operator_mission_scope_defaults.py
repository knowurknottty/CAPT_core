"""Operator planning keeps ResourceScope discriminators and their own fields."""

import pytest

from capt_runtime import commands
from capt_runtime.aggregates.human_approval import HumanApprovalAggregate
from capt_runtime.aggregates.mission_task import TaskAggregate
from capt_runtime.errors import ContractViolation
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore


def _launch(store, scope):
    service = RuntimeService(store)
    intent = {
        "schemaVersion": "1.0.0", "missionId": "fixture-mission", "taskId": "fixture-task",
        "requestId": "fixture-approval", "objective": "Preserve the exact declared scope",
        "scope": scope, "requiresApproval": True,
        "requestedCapability": "cap.scope-fixture", "operations": ["fixture.inspect"],
        "resource": "local-fixture", "operation": "FixtureInspect",
    }
    metadata = commands.command(
        command_id="fixture-mission", idempotency_key="fixture-mission",
        operation_fingerprint=commands.fingerprint("create_mission", intent),
        correlation_id="fixture-mission", actor_id="fixture-operator", actor_kind="human",
        issued_at="2026-12-08T00:00:00Z",
    )
    service.create_mission_with_approval(intent, metadata)
    task = store.require_state(TaskAggregate.stream_id("fixture-task"))
    approval = store.require_state(HumanApprovalAggregate.stream_id("fixture-approval"))
    return task["capabilityRequirements"][0]["scope"], approval["scope"]


@pytest.mark.parametrize(("scope", "expected"), [
    ({"kind": "tool", "toolIds": ["fixture.tool"]}, {"kind": "tool", "toolIds": ["fixture.tool"]}),
    ({"kind": "network", "hosts": ["example.test"]}, {"kind": "network", "hosts": ["example.test"]}),
    ({"kind": "repository", "repositoryId": "fixture-repo", "refPattern": "refs/heads/test"},
     {"kind": "repository", "repositoryId": "fixture-repo", "refPattern": "refs/heads/test"}),
    ({"kind": "none"}, {"kind": "none"}),
    ({"kind": "filesystem", "rootPath": "/tmp/fixture"},
     {"kind": "filesystem", "rootPath": "/tmp/fixture", "recursive": False}),
    ({"kind": "filesystem", "rootPath": "/tmp/fixture", "recursive": True},
     {"kind": "filesystem", "rootPath": "/tmp/fixture", "recursive": True}),
])
def test_scope_defaults_apply_to_filesystem_only(tmp_path, scope, expected):
    store = EventStore(str(tmp_path / "runtime.sqlite"))
    try:
        assert _launch(store, scope) == (expected, expected)
    finally:
        store.close()


@pytest.mark.parametrize("scope", [
    None, [], 7, {}, {"kind": "unsupported"}, {"kind": "tool", "toolIds": ["fixture.tool"], "recursive": False},
    {"kind": "filesystem", "rootPath": "relative"},
    {"kind": "filesystem", "rootPath": "/tmp/fixture", "recursive": "false"},
])
def test_invalid_scope_is_not_rewritten_or_committed(tmp_path, scope):
    store = EventStore(str(tmp_path / "runtime.sqlite"))
    try:
        with pytest.raises(ContractViolation):
            _launch(store, scope)
        assert store.head_sequence() == 0
    finally:
        store.close()
