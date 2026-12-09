from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from capt_runtime.tools.adapters.clawroulette import FixtureSeat
from capt_ui.operator.clawroulette_recovery import (
    capture_send_anchor,
    resolve_historical_send,
)
from test_clawroulette_fixture_adapter import (
    HOST,
    MEMBER,
    ROOM,
    SECRET,
    SimulatedCrash,
    _admit,
    _fire,
    _sha,
    fixture_broker,
)


def event(db, kind, payload, at=110):
    db.execute(
        "INSERT INTO events(at,event,payload) VALUES (?,?,?)",
        (at, kind, json.dumps(payload)),
    )


@pytest.fixture
def history(fixture_broker, tmp_path, monkeypatch, request):
    runtime, transport = fixture_broker
    state = tmp_path / "history"
    state.mkdir(mode=0o700)
    conf = json.dumps(
        {
            "protocol": "durable-v3",
            "recorded": True,
            "room": ROOM,
            "endpoint": transport.seat.endpoint,
        }
    ).encode()
    config = state / "config.json"
    config.write_bytes(conf)
    config.chmod(0o600)
    transport.seat = FixtureSeat(
        transport.seat.seat_id, ROOM, HOST, transport.seat.endpoint, _sha(conf)
    )
    db_path = state / "transport.sqlite"
    db = sqlite3.connect(db_path)
    db_path.chmod(0o600)
    db.executescript("""CREATE TABLE state(k TEXT PRIMARY KEY,v TEXT NOT NULL);
        CREATE TABLE commands(id TEXT PRIMARY KEY,kind TEXT NOT NULL,body TEXT NOT NULL,
        member TEXT,state TEXT NOT NULL,detail TEXT,created INTEGER NOT NULL);
        CREATE TABLE events(n INTEGER PRIMARY KEY,at INTEGER NOT NULL,event TEXT NOT NULL,payload TEXT NOT NULL);
        INSERT INTO state VALUES('phase','active'),('room','');""")
    db.executemany(
        "INSERT INTO state VALUES (?,?)", [("member", MEMBER), ("hostId", HOST)]
    )
    event(db, "group:roster", {}, at=50)
    db.commit()
    tool_request, operator, session = _admit(runtime, transport)
    anchor = capture_send_anchor(
        transport.seat, state, tool_request, operator_id=operator
    )
    transition = runtime.service.transition_tool_execution

    def crash(execution, target, patch, meta):
        if target == "effect_observed":
            raise SimulatedCrash
        return transition(execution, target, patch, meta)

    if getattr(request, "param", None) == "settled":
        assert _fire(runtime, tool_request, operator, session)["status"] == "succeeded"
    else:
        monkeypatch.setattr(runtime.service, "transition_tool_execution", crash)
        with pytest.raises(SimulatedCrash):
            _fire(runtime, tool_request, operator, session)
    fence = state / "capt-fixture-current-effect"
    assert transport.fence == anchor.execution_id
    fence.write_text(transport.fence, encoding="ascii")
    fence.chmod(0o600)
    command = anchor.effect.command_id
    wire = f"[cmd:{command}] " + SECRET.decode()
    db.execute(
        "INSERT INTO commands VALUES (?,?,?,?,?,?,?)",
        (
            command,
            "send",
            json.dumps({"wire": wire, "replyTo": None}),
            MEMBER,
            "confirmed",
            json.dumps({"sequence": 11, "member": MEMBER}),
            100,
        ),
    )
    event(db, "local:send_intent", {"id": command, "member": MEMBER}, at=101)
    event(
        db,
        "group:message",
        {
            "commandId": command,
            "groupId": ROOM,
            "memberId": MEMBER,
            "sequence": 11,
            "text": wire,
        },
    )
    db.commit()
    try:
        yield runtime, db, anchor, wire
    finally:
        db.close()


def test_corroborated_read_after_fresh_python_process(history):
    runtime, db, anchor, wire = history
    before = (
        Path(anchor.state / "transport.sqlite").read_bytes(),
        runtime.store.head_chain(),
    )
    parent = Path(__file__).resolve().parents[2]
    # Trusted fixture setup, no peer inputs. A fresh process reopens both
    # SQLite journals; the CAPT EventStore constructor is test-fixture only.
    child = """
import json,sys
from pathlib import Path
from capt_runtime.store import EventStore
from capt_runtime.tools.adapters.clawroulette import FixtureSeat, RoomEffect
from capt_ui.operator.clawroulette_recovery import HistoricalSendAnchor, resolve_historical_send
attrs=json.loads(sys.stdin.read())
attrs['state'] = Path(attrs['state'])
attrs['directory_identity'] = tuple(attrs['directory_identity'])
attrs['journal_identity'] = tuple(attrs['journal_identity'])
attrs['seat'] = FixtureSeat(**attrs['seat'])
attrs['effect'] = RoomEffect(**attrs['effect'])
s=EventStore(sys.argv[1])
try:
 assert s.verify_chain() == sys.argv[2]
 result=resolve_historical_send(HistoricalSendAnchor(**attrs), load_execution=s.load_state)
 print(json.dumps(result.__dict__))
finally: s.close()
"""
    from dataclasses import asdict

    out = subprocess.check_output(
        [sys.executable, "-c", child, runtime.store.path, before[1]],
        input=json.dumps(asdict(anchor), default=str),
        cwd=parent,
        env=os.environ.copy(),
        text=True,
        timeout=10,
    )
    assert json.loads(out) == {
        "classification": "corroborated",
        "kind": "own_echo",
        "sequence": 11,
        "wire_digest": _sha(wire.encode()),
    }
    assert SECRET.decode() not in out
    assert before == (
        Path(anchor.state / "transport.sqlite").read_bytes(),
        runtime.store.head_chain(),
    )


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("valid", "corroborated"),
        ("wrong-target", "no_proof"),
        ("wrong-member", "conflict"),
        ("missing-command", "no_proof"),
        ("earlier-than-intent", "conflict"),
    ],
)
def test_historical_receipt_requires_distinct_matching_confirmed_lookup(
    history, variant, expected
):
    runtime, db, anchor, _ = history
    effect = anchor.effect
    db.execute("DELETE FROM events WHERE event='group:message'")
    db.execute(
        "UPDATE commands SET detail=?",
        (json.dumps({"member": MEMBER, "sequence": 11, "reconciled": True}),),
    )
    event(
        db,
        "group:receipt",
        {"commandId": effect.command_id, "found": True, "sequence": 11},
        at=100 if variant == "earlier-than-intent" else 110,
    )
    if variant != "missing-command":
        db.execute(
            "INSERT INTO commands VALUES (?,?,?,?,?,?,?)",
            (
                "lookup",
                "receipt",
                json.dumps(
                    {
                        "target": "not-target"
                        if variant == "wrong-target"
                        else effect.command_id
                    }
                ),
                HOST if variant == "wrong-member" else MEMBER,
                "confirmed",
                json.dumps({"found": True}),
                108,
            ),
        )
    db.commit()
    result = resolve_historical_send(anchor, load_execution=runtime.store.load_state)
    assert result.classification == expected
    if expected == "corroborated":
        assert result.kind == "durable_lookup"


@pytest.mark.parametrize(
    "variant,expected",
    [
        ("wrong-instance", "conflict"),
        ("replaced-directory", "conflict"),
        ("old-evidence", "no_proof"),
        ("wrong-binding", "conflict"),
        ("wrong-fence", "conflict"),
        ("no-proof", "no_proof"),
    ],
)
def test_replaced_or_old_or_unbound_evidence_is_not_positive(
    history, variant, expected
):
    runtime, db, anchor, _ = history
    if variant == "wrong-instance":
        journal = anchor.state / "transport.sqlite"
        journal.rename(journal.with_suffix(".old"))
        shutil.copyfile(journal.with_suffix(".old"), journal)
        journal.chmod(0o600)
    elif variant == "replaced-directory":
        relocated = anchor.state.with_suffix(".old")
        anchor.state.rename(relocated)
        shutil.copytree(relocated, anchor.state)
    elif variant == "old-evidence":
        anchor = replace(anchor, after_event=11)
    elif variant == "wrong-binding":
        anchor = replace(anchor, fingerprint=_sha(b"not the approved request"))
    elif variant == "wrong-fence":
        (anchor.state / "capt-fixture-current-effect").write_text(
            "wrong", encoding="ascii"
        )
    else:
        db.execute("UPDATE commands SET state='unknown'")
        db.commit()
    assert (
        resolve_historical_send(
            anchor, load_execution=runtime.store.load_state
        ).classification
        == expected
    )


@pytest.mark.parametrize("history", ["settled"], indirect=True)
def test_native_settlement_classifies_without_repeating_effect(history):
    runtime, _, anchor, _ = history
    assert (
        resolve_historical_send(
            anchor, load_execution=runtime.store.load_state
        ).classification
        == "already_settled"
    )


def test_reader_corroborates_actual_pinned_loopback_before_native_observation(
    tmp_path, monkeypatch
):
    import test_clawroulette_fixture_adapter as fixture
    from capt_runtime.tools.adapters.clawroulette import SEND
    from capt_ui.operator.clawroulette_fixture import PinnedLoopbackSeatTransport

    original_admit = fixture._admit
    original_confirmation = PinnedLoopbackSeatTransport.confirmation
    anchors = {}
    seen = []

    def admit(runtime, transport, **kwargs):
        request, operator, session = original_admit(runtime, transport, **kwargs)
        if request["operation"] == SEND:
            anchor = capture_send_anchor(
                transport.seat, transport._state, request, operator_id=operator
            )
            anchors[anchor.effect.command_id] = (anchor, runtime.store)
        return request, operator, session

    def confirmation(transport, effect):
        outcome = original_confirmation(transport, effect)
        if effect.operation == SEND:
            anchor, store = anchors[effect.command_id]
            result = resolve_historical_send(anchor, load_execution=store.load_state)
            seen.append(result)
        return outcome

    monkeypatch.setattr(fixture, "_admit", admit)
    monkeypatch.setattr(PinnedLoopbackSeatTransport, "confirmation", confirmation)
    fixture.test_actual_loopback_join_then_send_under_distinct_exact_approvals(tmp_path)
    assert len(seen) == 1
    assert (seen[0].classification, seen[0].kind, seen[0].sequence) == (
        "corroborated",
        "own_echo",
        2,
    )
