"""Reviewed safe default: a route-mismatch phase stop fences its shared account."""
from contextlib import closing
import pytest
from capt_runtime.manifest_execution_contract import ManifestDenied
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.store import EventStore
from capt_runtime.aggregates.manifest_phase import project,stream_id
from test_manifest_phase_runtime import provision,issue,attach,ACTOR,GOV
from test_manifest_phase_wire import frame
from test_manifest_probe_stream import Peer

def test_a_wrong_model_name_in_one_grant_and_the_next_grant():
    with closing(EventStore(":memory:")) as store:
        key=Ed25519PrivateKey.generate(); kw=dict(key=key,pool_tokens=3000,pool_cost=30000)
        svc,clock,i,g,o=provision(store,**kw); issue(svc,i,g,o); rt=attach(svc,g,o); a=g["grantId"]; m=project(store.require_state(stream_id(a)))
        rt.reserve(a,"c1",actor=ACTOR,command_id="r1")
        p=Peer([frame({"id":"gen-x","model":"another/model","provider":m.endpoint,"choices":[{"delta":{"content":"x"},"finish_reason":None}]})])
        try: rt.execute_offline_fixture(a,"c1",transport=p.transport,actor=ACTOR,command_id="d1")
        finally: p.close()
        s=store.require_state(stream_id(a)); assert s["paused"] and s["pauseReason"]=="route_mismatch"
        svc2,_,i2,g2,o2=provision(store,suffix="-b",**kw); issue(svc2,i2,g2,o2,"-b")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="MEA_ACCOUNT_FENCED"):
            attach(svc2,g2,o2,"-b")
        assert store.head_sequence()==head and store.load_state(stream_id(g2["grantId"])) is None
