"""Real-filesystem qualification for the fixture-only new-ledger boundary."""

import dataclasses
import hashlib
import os
import json
import shutil
import sqlite3

import pytest

from capt_runtime.ledger_provisioning_fixture import (
    AttachmentDenied,
    FixtureDescriptor,
    attach_genesis,
    provision_genesis,
)

pytestmark = pytest.mark.skipif(
    not hasattr(sqlite3.Connection, "serialize"),
    reason="synthetic in-memory SQLite snapshot needs Python 3.11+ serialization",
)


@pytest.fixture
def fixture(tmp_path):
    scratch = tmp_path / "trusted-scratch"
    scratch.mkdir(mode=0o700)
    fd = os.open(scratch, os.O_RDONLY | os.O_DIRECTORY)
    try:
        desc = FixtureDescriptor(
            ledger_id="meetings", instance_id="instance-one",
            domain="internal-meeting", key_id="test-key",
        )
        yield fd, scratch, desc, os.urandom(32)
    finally:
        os.close(fd)


def test_exclusive_provision_and_read_only_attach(fixture):
    fd, scratch, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    root = scratch / pin.root_name
    assert sorted(p.name for p in root.iterdir()) == ["genesis.sqlite3", "identity.json"]
    assert (root.stat().st_mode & 0o777) == 0o700
    assert all((p.stat().st_mode & 0o777) == 0o600 for p in root.iterdir())
    verified = attach_genesis(fd, desc, key, pin)
    assert verified == (root / "genesis.sqlite3").read_bytes()
    assert key not in verified and key not in (root / "identity.json").read_bytes()
    with sqlite3.connect(":memory:") as db:
        db.deserialize(verified)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    with pytest.raises(AttachmentDenied):
        provision_genesis(fd, desc, key)
    assert verified == attach_genesis(fd, desc, key, pin)


@pytest.mark.parametrize("name", ["ledger_id", "instance_id", "domain", "key_id"])
def test_wrong_namespace_even_with_same_key(fixture, name):
    fd, _, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, dataclasses.replace(desc, **{name: "not-original"}), key, pin)


def test_wrong_key_and_foreign_trusted_parent(fixture):
    fd, scratch, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, desc, os.urandom(32), pin)
    foreign = scratch / "foreign-parent"
    foreign.mkdir(mode=0o700)
    other = os.open(foreign, os.O_RDONLY | os.O_DIRECTORY)
    try:
        shutil.copytree(scratch / pin.root_name, foreign / pin.root_name)
        with pytest.raises(AttachmentDenied):
            attach_genesis(other, desc, key, pin)
    finally:
        os.close(other)


@pytest.mark.parametrize(
    "change", ["root-copy", "root-symlink", "marker-copy", "db-copy", "marker-symlink",
               "db-symlink", "marker-hardlink", "db-hardlink", "db-rewrite",
               "marker-rewrite", "missing-marker", "missing-db", "sidecar", "unsafe-mode",
               "fifo", "marker-oversize", "db-header"],
)
def test_foreign_or_torn_roots_never_open_sqlite(fixture, monkeypatch, change):
    fd, scratch, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    root = scratch / pin.root_name
    marker, db = root / "identity.json", root / "genesis.sqlite3"
    outside = scratch / "parked"
    if change.startswith("root-"):
        root.rename(outside)
        if change == "root-copy":
            shutil.copytree(outside, root)
        else:
            root.symlink_to(outside, target_is_directory=True)
    elif change.endswith("-copy") or change.endswith("-symlink"):
        path = marker if change.startswith("marker-") else db
        path.rename(outside)
        if change.endswith("-copy"):
            shutil.copy2(outside, path)
        else:
            path.symlink_to(outside)
    elif change.endswith("-hardlink"):
        os.link(marker if change.startswith("marker-") else db, outside)
    elif change in {"db-rewrite", "marker-rewrite"}:
        path = db if change.startswith("db-") else marker
        content = path.read_bytes()
        path.write_bytes(content[:-1] + bytes([content[-1] ^ 1]))
    elif change == "missing-marker":
        marker.unlink()
    elif change == "missing-db":
        db.unlink()
    elif change == "sidecar":
        (root / "genesis.sqlite3-wal").touch()
    elif change == "unsafe-mode":
        db.chmod(0o644)
    elif change == "fifo":
        db.unlink()
        os.mkfifo(db, 0o600)
    elif change == "marker-oversize":
        marker.write_bytes(b"x" * 5000)
    elif change == "db-header":
        with db.open("r+b") as f:
            f.write(b"NOT SQLITE")
    before = sorted(p.name for p in root.iterdir())
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("SQLite opened"))
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, desc, key, pin)
    assert sorted(p.name for p in root.iterdir()) == before


def test_crash_before_identity_publication_never_auto_recovers(fixture):
    fd, scratch, desc, key = fixture
    pid = os.fork()
    if pid == 0:
        from capt_runtime import ledger_provisioning_fixture as module
        checked_write = module._write_all
        def cutoff(file_fd, data):
            if data.startswith(b"{"):
                checked_write(file_fd, data[:9])
                os.fsync(file_fd)
                os._exit(73)
            checked_write(file_fd, data)
        module._write_all = cutoff
        provision_genesis(fd, desc, key)
        os._exit(74)
    _, status = os.waitpid(pid, 0)
    assert os.waitstatus_to_exitcode(status) == 73
    root, = scratch.iterdir()
    before = {p.name: p.read_bytes() for p in root.iterdir()}
    assert len(before["identity.json"]) == 9
    with pytest.raises(AttachmentDenied):
        provision_genesis(fd, desc, key)
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, desc, key, None)
    assert {p.name: p.read_bytes() for p in root.iterdir()} == before


def test_external_hash_alone_is_not_marker_authentication(fixture):
    fd, scratch, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    path = scratch / pin.root_name / "identity.json"
    marker = json.loads(path.read_bytes())
    marker["payload"]["genesis"] = "forged"
    forged = json.dumps(marker, sort_keys=True, separators=(",", ":")).encode("ascii")
    path.write_bytes(forged)
    untrusted_pin = dataclasses.replace(pin, marker_digest=hashlib.sha256(forged).hexdigest())
    with pytest.raises(AttachmentDenied, match="did not authenticate"):
        attach_genesis(fd, desc, key, untrusted_pin)


def test_private_parent_fd_required_for_provision_and_attach(fixture):
    fd, scratch, desc, key = fixture
    pin = provision_genesis(fd, desc, key)
    scratch.chmod(0o755)
    with pytest.raises(AttachmentDenied):
        provision_genesis(fd, dataclasses.replace(desc, instance_id="new-instance"), key)
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, desc, key, pin)
    assert [p.name for p in scratch.iterdir()] == [pin.root_name]


def test_existing_live_like_root_is_never_opened_or_changed(fixture, monkeypatch):
    fd, scratch, desc, key = fixture
    root = scratch / ("capt-ledger-fixture-" + desc.instance_id)
    root.mkdir(mode=0o700)
    untouched = root / "existing.sqlite3"
    untouched.write_bytes(b"sentinel for existing state")
    monkeypatch.setattr(sqlite3, "connect", lambda *a, **k: pytest.fail("SQLite opened"))
    with pytest.raises(AttachmentDenied):
        provision_genesis(fd, desc, key)
    with pytest.raises(AttachmentDenied):
        attach_genesis(fd, desc, key, None)
    assert list(root.iterdir()) == [untouched]
    assert untouched.read_bytes() == b"sentinel for existing state"
