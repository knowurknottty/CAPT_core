"""Offline private filesystem/ledger bootstrap; no actual service listener."""
from contextlib import closing
import json
import os

import pytest
from capt_runtime import manifest_provider_service as host
from capt_runtime.aggregates.offline_probe import STREAM
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.store import EventStore
from test_manifest_provider_grant import provision,_scratch_credential,grant_meta
from test_manifest_probe_authority import ISSUED,COMMIT


def private(path,data):
    path.write_bytes(data); path.chmod(0o600)


def prepare(root):
    root.mkdir(mode=0o700)
    private(root/"service.lock",b"")
    private(root/"PROVIDER-MANHATTAN",host.MARKER)
    key=os.urandom(32)
    private(root/"ledger.key",key)
    return key


def test_lock_and_marker(tmp_path):
    root=(tmp_path/"state").resolve()
    prepare(root)
    with host.exclusive_provider_state(root):
        with pytest.raises(ManifestDenied,match="R0_SERVICE_ALREADY_OWNED"):
            with host.exclusive_provider_state(root): pytest.fail("duplicate writer")
    private(root/"PROVIDER-MANHATTAN",b"manhattan-r0-offline-v1\n")
    with pytest.raises(ManifestDenied):
        with host.exclusive_provider_state(root): pytest.fail("wrong marker")


@pytest.mark.parametrize("native", [False, True])
def test_preexisting_private_ledger_replay_and_startup(tmp_path,monkeypatch,native):
    root=(tmp_path/"state").resolve()
    key=prepare(root)
    with closing(EventStore(str(root/"ledger.sqlite3"),explicit_state_key=key)) as store:
        svc,i,g,opts=provision(store,native=native)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        _scratch_credential(svc,root/"credentials")
        rt=svc.provider_probe_runtime()
        gov=("governance_kernel","gov-1"); actor=("execution_plane","exec-cvw")
        rt.open_account(account_id="fixture-account",token_limit=10**9,cost_limit=10**15,actor=gov,command_id="account")
        rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="attach",
            **{k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision","count_file","count_digest","count_plans","count_policies") if k in opts})
        rt.reserve(g["grantId"],"fixture-1",actor=actor,command_id="abandoned")
        pub=rt._verifier.public_key_bytes
        for filename,data in (("operator.pub",pub),("r0-calls.csv",opts["call_bytes"]),
                              ("r0-prompts.jsonl",opts["prompt_bytes"]),("r0-settings.json",opts["settings_bytes"])):
            private(root/filename,data)
        cfg={"runningCommit":COMMIT,"operatorKeyDigest":digest(pub),"credentialRoot":str(root/"credentials"),
            "credentialName":"fake-key","grantId":g["grantId"],"actorId":actor[1],"governanceActorId":gov[1],
            "driverUid":os.geteuid()+1,"socketGid":os.getegid(),"socketPath":str(root/"never-bound.sock"),
            "modelKey":opts["model_key"],"providerName":opts["provider_name"],"precision":opts["expected_precision"]}
        private(root/"provider-service.json",json.dumps(cfg).encode())
    # Synthetic historical commit and clock only. Actual source verification
    # and separate nonadmin account/listener belong to the qualified host.
    monkeypatch.setattr(host,"verify_running_source",lambda expected: expected==COMMIT or pytest.fail("wrong pin"))
    with host.exclusive_provider_state(root), closing(host.open_provider_store(root)) as store:
        private(root/"provider-service.json",b'{"runningCommit":"duplicate",'+json.dumps(cfg).encode()[1:])
        with pytest.raises(ValueError,match="DUPLICATE_FIELD"):
            host.load_supervisor(root,store)
        private(root/"provider-service.json",json.dumps(cfg).encode())
        if not native:
            with pytest.raises(ManifestDenied,match="R0_SERVICE_NATIVE_MANIFEST_REQUIRED"):
                host.load_supervisor(root,store)
            return
        private(root/"operator.pub",bytes(32))
        with pytest.raises(ManifestDenied,match="MEA_APPROVAL_TRUST_ANCHOR"):
            host.load_supervisor(root,store)
        private(root/"operator.pub",pub)
        config,s=host.load_supervisor(root,store)
        s.runtime.clock=lambda:ISSUED
        s.start(start_sweeper=False)
        try:
            assert s._phase()["paused"] and s._phase()["attempts"]["fixture-1"]["receipt"]["ending"]=="reissue_exhausted"
            host._verified_snapshots(store)
        finally: assert s.stop()
    assert not (root/"never-bound.sock").exists()


def test_stale_socket_never_removes_regular_file_or_symlink(tmp_path):
    parent=tmp_path.resolve()
    path=parent/"stale.sock"
    assert not host.remove_stale_listener(path,socket_gid=os.getegid())
    path.write_bytes(b"keep")
    with pytest.raises(ManifestDenied,match="R0_SERVICE_STALE_SOCKET"):
        host.remove_stale_listener(path,socket_gid=os.getegid())
    assert path.read_bytes()==b"keep"
    link=parent/"link.sock"
    link.symlink_to(path)
    with pytest.raises(ManifestDenied,match="R0_SERVICE_STALE_SOCKET"):
        host.remove_stale_listener(link,socket_gid=os.getegid())
    assert link.is_symlink()


def test_stale_socket_refuses_live_then_removes_closed():
    import socket
    import tempfile
    from pathlib import Path
    with tempfile.TemporaryDirectory(dir="/tmp",prefix="r53-") as root:
        path=Path(root).resolve()/"owned.sock"
        with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
            try:
                listener.bind(str(path))
            except PermissionError:
                pytest.skip("host denies AF_UNIX bind; requires qualified isolated host")
            path.chmod(0o660)
            listener.listen(2)
            with pytest.raises(ManifestDenied,match="R0_SERVICE_SOCKET_ACTIVE"):
                host.remove_stale_listener(path,socket_gid=os.getegid())
            assert path.exists()
        assert host.remove_stale_listener(path,socket_gid=os.getegid())
        assert not path.exists()
