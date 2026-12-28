"""Real SQLite failures in scratch ledgers; no product data is directly written."""
from __future__ import annotations
import base64
import os
import sqlite3

import pytest

from capt_runtime.manifest_execution_contract import Liability
from capt_runtime.manifest_probe_runtime import STREAM, SyntheticResult
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_manifest_probe_authority import COMMIT, ISSUED
from test_manifest_probe_runtime import Harness, EXEC, GOV


@pytest.fixture(autouse=True)
def scratch_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(os.urandom(32)).decode())


def limit_pages(store):
    # Fault injection into SQLite's real storage engine, not the ledger data.
    store._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    pages=store._conn.execute("PRAGMA page_count").fetchone()[0]
    assert store._conn.execute(f"PRAGMA max_page_count={pages}").fetchone()[0]==pages


def restore_pages(store):
    store._conn.execute("PRAGMA max_page_count=1073741823")


def test_sqlite_full_before_reservation_no_hold(tmp_path):
    store=EventStore(str(tmp_path/"ledger.db"))
    try:
        h=Harness(store)
        head=store.head_sequence()
        limit_pages(store)
        with pytest.raises(sqlite3.Error) as err:
            h.reserve(1)
        assert err.value.sqlite_errorcode==sqlite3.SQLITE_FULL
        assert not store._conn.in_transaction
        assert store.head_sequence()==head and h.liability()==Liability(0,0)
        assert full_replay(store).aggregates[STREAM]==h.state()
        restore_pages(store)
        h.reserve(1)
        assert h.liability()==Liability(3500,7686000)
    finally:
        store.close()


def test_full_after_provider_before_settlement_retains_hold(tmp_path):
    store=EventStore(str(tmp_path/"ledger.db"))
    try:
        h=Harness(store)
        h.reserve(1)
        # A test-only pressure table consumes spare pages; it is never read
        # by EventStore or used as an authority record.
        store._conn.execute("CREATE TABLE test_page_pressure (payload BLOB)")
        counter=[]
        def provider(body,timeout):
            counter.append(body)
            limit_pages(store)
            for _ in range(1000):
                try:
                    store._conn.execute("INSERT INTO test_page_pressure VALUES (zeroblob(3500))")
                except sqlite3.Error as e:
                    assert e.sqlite_errorcode==sqlite3.SQLITE_FULL
                    break
            else:
                pytest.fail("page cap was not exhausted")
            return SyntheticResult("complete",b"answer",h.plan.model,h.plan.endpoint,100,100,100)
        with pytest.raises(sqlite3.Error) as err:
            h.runtime.execute(h.key,"fixture-1",body=h.body(1),provider=provider,
                              actor=EXEC,command_id="full-after-send")
        assert err.value.sqlite_errorcode==sqlite3.SQLITE_FULL
        assert counter==[h.body(1)] and not store._conn.in_transaction
        assert h.phase()["attempts"]["fixture-1"]["state"]=="started"
        assert h.liability()==Liability(3500,7686000)
        restore_pages(store)
        h.runtime.recover_abandoned(h.key,"fixture-1",actor=GOV,command_id="recover-full")
        assert h.liability()==Liability(3500,7686000)
        assert h.phase()["attempts"]["fixture-1"]["state"]=="indeterminate"
        assert full_replay(store).aggregates[STREAM]==h.state()
    finally:
        store.close()


def test_sqlite_locked_admission_no_partial_commit(tmp_path):
    db=str(tmp_path/"ledger.db")
    store=EventStore(db)
    other=EventStore(db)
    try:
        h=Harness(store)
        other._conn.execute("PRAGMA busy_timeout=50")
        rt=RuntimeService(other).offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        head=store.head_sequence()
        with store.transaction():
            with pytest.raises(sqlite3.Error) as err:
                rt.reserve(h.key,"fixture-1",actor=EXEC,command_id="locked")
            assert err.value.sqlite_errorcode==sqlite3.SQLITE_BUSY
        assert store.head_sequence()==head and h.liability()==Liability(0,0)
        rt.reserve(h.key,"fixture-1",actor=EXEC,command_id="after-lock")
        assert h.liability()==Liability(3500,7686000)
    finally:
        other.close()
        store.close()
