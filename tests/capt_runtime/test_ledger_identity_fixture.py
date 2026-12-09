import base64
import secrets

import pytest

from capt_runtime.ledger_identity_fixture import (
    FixtureLedgerIdentity,
    LedgerIdentityDenied,
)
from capt_runtime.store import EventStore
from test_ledger import _mission_cmd, _valid_mission_spec
from capt_runtime.services import RuntimeService


COORD = {"table": "events", "column": "envelope_json", "row_key": "event-01"}


def test_roundtrip_and_store_swap_with_independently_provisioned_keys():
    a = FixtureLedgerIdentity(
        ledger_id="meetings", instance_id="instance-a", key=secrets.token_bytes(32)
    )
    b = FixtureLedgerIdentity(
        ledger_id="project-alpha", instance_id="instance-b", key=secrets.token_bytes(32)
    )
    marker = a.genesis()
    record = a.seal_record(marker=marker, **COORD, clear=b"event")
    assert a.open_record(marker=marker, **COORD, record=record) == b"event"
    with pytest.raises(LedgerIdentityDenied):
        b.open_record(marker=marker, **COORD, record=record)
    with pytest.raises(LedgerIdentityDenied):
        b.open_record(marker=b.genesis(), **COORD, record=record)


@pytest.mark.parametrize("change", ["ledger_id", "instance_id", "key"])
def test_genesis_binds_identity_even_with_shared_key_control(change):
    args = {
        "ledger_id": "meetings",
        "instance_id": "instance-a",
        "key": secrets.token_bytes(32),
    }
    a = FixtureLedgerIdentity(**args)
    new = secrets.token_bytes(32) if change == "key" else "changed-id"
    b = FixtureLedgerIdentity(**{**args, change: new})
    with pytest.raises(LedgerIdentityDenied):
        b.verify_genesis(a.genesis())
    marker = b.genesis()
    with pytest.raises(LedgerIdentityDenied):
        b.open_record(
            marker=marker,
            **COORD,
            record=a.seal_record(marker=a.genesis(), **COORD, clear=b"event"),
        )


@pytest.mark.parametrize("coord", ["table", "column", "row_key"])
def test_row_location_is_authenticated(coord):
    store = FixtureLedgerIdentity(
        ledger_id="meetings", instance_id="instance-a", key=secrets.token_bytes(32)
    )
    marker = store.genesis()
    record = store.seal_record(marker=marker, **COORD, clear=b"event")
    with pytest.raises(LedgerIdentityDenied):
        store.open_record(marker=marker, **{**COORD, coord: "different"}, record=record)
    with pytest.raises(LedgerIdentityDenied):
        store.verify_genesis(record)


def test_legacy_eventstore_untouched_and_legacy_ciphertext_rejected_by_v2(
    tmp_path, monkeypatch
):
    key = secrets.token_bytes(32)
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(key).decode())
    db = tmp_path / "test-legacy.db"
    legacy = EventStore(str(db))
    RuntimeService(legacy).create_mission(_valid_mission_spec(), _mission_cmd())
    expected = legacy.read_events()
    ciphertext = legacy._seal_json(
        {"fixture": True}, table="events", column="envelope_json", key="event-01"
    )
    legacy.close()
    before = db.read_bytes()
    proof = FixtureLedgerIdentity(
        ledger_id="meetings", instance_id="instance-a", key=key
    )
    for old in (ciphertext, "plaintext", "capt-ledger-v2:AAAA", "capt-ledger-v2:!"):
        with pytest.raises(LedgerIdentityDenied):
            proof.open_record(marker=proof.genesis(), **COORD, record=old)
    assert db.read_bytes() == before
    legacy = EventStore(str(db))
    try:
        assert legacy.head_chain() == legacy.verify_chain()
        assert expected == legacy.read_events()
    finally:
        legacy.close()
