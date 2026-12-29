"""Detached preparation and real delayed issuance with synthetic sources only."""
import base64
import copy
import json
from contextlib import closing

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from capt_runtime.manifest_execution_contract import ManifestDenied, digest
from capt_runtime.manifest_provider_authority import R0_APPROVED_MODEL_NAMES
from capt_runtime.manifest_r0_setup import prepare, verify_prepared
from capt_runtime.manifest_probe_authority import utc_timestamp
from capt_runtime.manifest_provider_transport import register_service_credential
from capt_runtime.store import EventStore
from test_manifest_route_probe import sources
from test_manifest_prompt_counts import fixture, raw
from test_manifest_provider_grant import provision, grant_meta
from test_manifest_probe_authority import ISSUED, EXPIRES, COMMIT


def inputs():
    calls, prompts, settings = sources()
    rows, _, _ = fixture()
    s = json.loads(settings)
    sample = s["models"].pop("FIX")
    data = {"models": {}, "counts": b"", "settings": b""}
    config = dict(code_commit=COMMIT, manifest_id="r0-test", grant_id="r0-test-grant",
                  actor_id="exec-r0", account_identity="account-test", credential_name="credential-test",
                  not_before_epoch=ISSUED-10, expires_at_epoch=EXPIRES,
                  model_key="M1", routes={}, source_hashes={},
                  account_token_limit=3*1053100, account_cost_limit=3*2312607600)
    all_rows = []
    for i, model in enumerate(R0_APPROVED_MODEL_NAMES, 1):
        k = f"M{i}"
        settings_model = copy.deepcopy(sample)
        settings_model["model"] = model
        s["models"][k] = settings_model
        data["models"][k] = dict(calls=calls.replace(b",FIX,fixture/model,", f",{k},{model},".encode()), prompts=prompts)
        all_rows.extend(dict(r, model_key=k) for r in rows)
        config["routes"][k] = dict(model_id=model, provider_name="Fixture", precision="fp8",
            count_policy={x: rows[0][x] for x in ("tokenizer_backend","tokenizer_version","tokenizer_asset_sha256","counting_policy")})
    data["counts"] = raw(all_rows)
    data["settings"] = json.dumps(s).encode()
    config["source_hashes"] = {k:digest(data[k]) for k in ("counts","settings")}
    config["source_hashes"]["models"] = {k:{n:digest(b) for n,b in v.items()} for k,v in data["models"].items()}
    key = Ed25519PrivateKey.generate()
    config["operator_key_digest"] = digest(key.public_key().public_bytes_raw())
    return config,data,key


def test_prepare_verify_and_denials():
    config,data,key = inputs()
    pub = key.public_key().public_bytes_raw()
    p = prepare(config,data,pub)
    sig = key.sign(p.message)
    assert json.loads(p.context.manifest_raw)["max_calls"] == 99
    assert p.account_tokens == 3*1053100
    kwargs = dict(manifest=p.context.manifest_raw,message=p.message,signature=sig,now_epoch=ISSUED)
    assert verify_prepared(p,pub,**kwargs)["manifestDigest"] == digest(p.context.manifest_raw)
    for mutation in (dict(manifest=p.context.manifest_raw+b" "),dict(message=p.message+b" "),
                     dict(signature=bytes(64)),dict(now_epoch=EXPIRES),dict(now_epoch=ISSUED-11)):
        with pytest.raises(ManifestDenied): verify_prepared(p,pub,**(kwargs|mutation))
    for field in ("account_token_limit","account_cost_limit"):
        for delta in (-1,1):
            with pytest.raises(ManifestDenied,match="R0_SETUP_ACCOUNT_LIMIT"):
                prepare(config|{field:config[field]+delta},data,pub)
    with pytest.raises(ManifestDenied,match="R0_SETUP_SOURCE_PIN"):
        prepare(config,data|{"counts":data["counts"]+b"\n"},pub)


def test_grant_issue_time_distinct_from_signed_not_before(monkeypatch):
    # Start with existing test fixture, then use a genuinely later issue time
    # while retaining its original signed lower bound. No signature changes.
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(bytes(32)).decode())
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts = provision(store,native=True)
        actual = ISSUED+3
        svc._provider_clock = lambda:actual
        g["issuedAt"] = utc_timestamp(actual)
        md = grant_meta("delayed-issue",g,"fixture-use")
        md["issuedAt"] = utc_timestamp(actual)
        out = svc.issue_provider_probe_grant(i["requestId"],g,md,**opts)
        assert out["grantState"] == "granted"


def test_initial_phase_real_store_no_dispatch(tmp_path):
    from capt_runtime.manifest_r0_setup import attach_initial_phase
    from capt_runtime.manifest_provider_transport import register_service_credential
    from capt_runtime.aggregates.offline_probe import STREAM
    config,data,key=inputs()
    pub=key.public_key().public_bytes_raw()
    p=prepare(config,data,pub)
    cred=(tmp_path/"credentials").resolve()
    cred.mkdir(mode=0o700)
    f=cred/"provider-account-test.key"
    f.write_bytes(b"synthetic-test-only-"+b"x"*32)
    f.chmod(0o600)
    register_service_credential(cred,account_id=config["account_identity"],credential_name=config["credential_name"])
    args=dict(manifest=p.context.manifest_raw,message=p.message,signature=key.sign(p.message),
        credential_root=cred,credential_name=config["credential_name"],clock=lambda:ISSUED)
    with closing(EventStore(":memory:",explicit_state_key=bytes(32))) as store:
        with pytest.raises(ManifestDenied):
            attach_initial_phase(store,p,pub,**(args|{"signature":bytes(64)}))
        assert store.head_sequence()==0
        result=attach_initial_phase(store,p,pub,**args)
        assert result["status"]=="attached_not_dispatched"
        state=store.require_state(STREAM)
        assert not state["phases"][config["grant_id"]]["attempts"]
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="R0_SETUP_EXISTING_LEDGER"):
            attach_initial_phase(store,p,pub,**args)
        assert store.head_sequence()==head


def test_initialize_private_host_files_and_load(tmp_path,monkeypatch):
    import os
    from capt_runtime import manifest_r0_setup as setup
    from capt_runtime import manifest_provider_service as host
    config,data,key=inputs()
    pub=key.public_key().public_bytes_raw()
    p=prepare(config,data,pub)
    root=(tmp_path/"state").resolve()
    root.mkdir(mode=0o700)
    creds=root/"credentials"
    creds.mkdir(mode=0o700)
    f=creds/"provider-account-test.key"
    f.write_bytes(b"synthetic-test-only-"+b"x"*32)
    f.chmod(0o600)
    monkeypatch.setattr(setup.time,"time",lambda:ISSUED)
    args=dict(manifest=p.context.manifest_raw,message=p.message,signature=key.sign(p.message),
        config=config,state_dir=root,driver_uid=os.geteuid()+1,socket_gid=1234,
        socket_path=tmp_path.resolve()/"no-listener.sock")
    with pytest.raises(ManifestDenied):
        setup.initialize(p,pub,**(args|{"signature":bytes(64)}))
    assert {x.name for x in root.iterdir()}=={"credentials"}
    assert setup.initialize(p,pub,**args)["status"]=="attached_not_dispatched"
    with pytest.raises(ManifestDenied,match="R0_SETUP_STATE_NOT_FRESH"):
        setup.initialize(p,pub,**args)
    monkeypatch.setattr(host,"verify_running_source",lambda expected: expected==COMMIT or pytest.fail("pin"))
    with host.exclusive_provider_state(root),closing(host.open_provider_store(root)) as store:
        cfg,supervisor=host.load_supervisor(root,store)
        assert cfg["grantId"]==config["grant_id"]
        assert not supervisor._phase()["attempts"]
    assert not args["socket_path"].exists()


def test_rotation_preserves_single_account_and_rejects_repeat(tmp_path,monkeypatch):
    import os
    from capt_runtime import manifest_r0_setup as setup
    from capt_runtime import manifest_provider_service as host
    from capt_runtime.aggregates.offline_probe import STREAM
    config,data,key=inputs()
    pub=key.public_key().public_bytes_raw()
    p=prepare(config,data,pub)
    root=(tmp_path/"state").resolve()
    root.mkdir(mode=0o700)
    creds=root/"credentials"
    creds.mkdir(mode=0o700)
    f=creds/"provider-account-test.key"
    f.write_bytes(b"synthetic-test-only-"+b"x"*32)
    f.chmod(0o600)
    monkeypatch.setattr(setup.time,"time",lambda:ISSUED)
    monkeypatch.setattr(host,"verify_running_source",lambda expected: expected==COMMIT or pytest.fail("pin"))
    init_args=dict(manifest=p.context.manifest_raw,message=p.message,signature=key.sign(p.message),
        config=config,state_dir=root,driver_uid=os.geteuid()+1,socket_gid=1234,
        socket_path=tmp_path.resolve()/"no-listener.sock")
    setup.initialize(p,pub,**init_args)
    second=config|{"model_key":"M2","grant_id":"second-grant","manifest_id":"second-manifest"}
    q=prepare(second,data,pub)
    args=dict(manifest=q.context.manifest_raw,message=q.message,signature=key.sign(q.message),config=second,state_dir=root)
    with pytest.raises(ManifestDenied,match="R0_SETUP_PRIOR_PHASE_NOT_CLOSED"):
        setup.rotate(q,pub,**args)
    assert not list(root.glob("phase-*"))
    with host.exclusive_provider_state(root),closing(host.open_provider_store(root)) as store:
        _,sup=host.load_supervisor(root,store)
        sup.runtime.pause(config["grant_id"],actor=("governance_kernel","r0-governance"),command_id="test-pause")
        before=store.require_state(STREAM)["accounts"]
    assert setup.rotate(q,pub,**args)["status"]=="attached_not_dispatched"
    with host.exclusive_provider_state(root),closing(host.open_provider_store(root)) as store:
        cfg,sup=host.load_supervisor(root,store)
        assert cfg["grantId"]=="second-grant"
        state=store.require_state(STREAM)
        assert state["accounts"]==before
        assert len(state["phases"])==2
        assert not sup._phase()["attempts"]
        sup.runtime.pause("second-grant",actor=("governance_kernel","r0-governance"),command_id="test-pause-2")
    with pytest.raises(ManifestDenied,match="R0_SETUP_PRIOR_PHASE_NOT_CLOSED"):
        setup.rotate(q,pub,**args)
    assert len(list(root.glob("phase-*")))==1


@pytest.mark.parametrize("ticks,ok",[(1,True),(4,True),(5,False)])
def test_clock_tick_during_issuance_is_repeated_without_a_trace(tmp_path,monkeypatch,ticks,ok):
    from capt_runtime import services as services_module
    from capt_runtime.manifest_r0_setup import attach_initial_phase
    config,data,key=inputs()
    pub=key.public_key().public_bytes_raw()
    p=prepare(config,data,pub)
    cred=(tmp_path/"credentials").resolve()
    cred.mkdir(mode=0o700)
    f=cred/"provider-account-test.key"
    f.write_bytes(b"synthetic-test-only-"+b"x"*32)
    f.chmod(0o600)
    register_service_credential(cred,account_id="account-test",credential_name=config["credential_name"])
    now=[ISSUED]; left=[ticks]; heads=[]
    original=services_module.RuntimeService.issue_provider_probe_grant
    with closing(EventStore(":memory:",explicit_state_key=bytes(32))) as store:
        def issue(self,*args,**kwargs):
            heads.append(store.head_sequence())
            if left[0]:
                left[0]-=1
                reads=[0]
                clock=self._provider_clock
                def ticking():
                    reads[0]+=1
                    if reads[0]==2: now[0]+=1
                    return clock()
                self._provider_clock=ticking
                try: return original(self,*args,**kwargs)
                finally: self._provider_clock=clock
            return original(self,*args,**kwargs)
        monkeypatch.setattr(services_module.RuntimeService,"issue_provider_probe_grant",issue)
        args=dict(manifest=p.context.manifest_raw,message=p.message,signature=key.sign(p.message),
            credential_root=cred,credential_name=config["credential_name"],clock=lambda:now[0])
        if ok:
            assert attach_initial_phase(store,p,pub,**args)["status"]=="attached_not_dispatched"
        else:
            with pytest.raises(ManifestDenied,match="R0_PROVIDER_ISSUE_CLOCK_CHANGED"):
                attach_initial_phase(store,p,pub,**args)
        assert len(heads)==min(ticks+1,5) and len(set(heads))==1
