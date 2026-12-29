import json
import pytest
from capt_runtime import manifest_phase_wire as w
from capt_runtime.manifest_execution_contract import digest
from capt_runtime.offline_probe_sse import initial as r0_initial,ingest as r0_ingest
from test_manifest_execution_contract import load

def frame(obj):
    return b"data: "+json.dumps(obj,ensure_ascii=False).encode()+b"\n\n"

def chunks(m,*,finish="stop",model=None,provider=None,usage=True,done=True,content="héllo",completion=2):
    identity={"id":"synthetic-generation","model":model or m.model,"provider":provider or m.endpoint}
    raw=frame({**identity,"choices":[{"delta":{"reasoning":"private thought","content":content},"finish_reason":None}]})
    if finish is not None:
        raw+=frame({**identity,"choices":[{"delta":{},"finish_reason":finish}]})
    if usage:
        raw+=frame({**identity,"choices":[],"usage":{"prompt_tokens":2,"completion_tokens":completion,
            "total_tokens":2+completion,"cost":0.000000001,"completion_tokens_details":{"reasoning_tokens":1}}})
    if done:raw+=b"data: [DONE]\n\n"
    return raw

def fold(m,raw):
    c=m.calls["c1"]; state=w.initial(c)
    for i,start in enumerate(range(0,len(raw),7),1):state=w.ingest(state,raw[start:start+7],i)
    return state

def test_exact_visible_no_reasoning_and_r0_unchanged():
    m=load(); c=m.calls["c1"]; raw=chunks(m); state=fold(m,raw)
    a=w.conclude(state,m,c)
    assert a.ending=="wire_complete" and a.visible=="héllo" and a.visible_digest==digest("héllo".encode())
    assert a.tokens==4 and a.cost_units==10 and not a.stop_phase
    r0=r0_ingest(r0_initial(c.token_limit,normalize_cost=True),raw,1)
    assert "visible" not in r0 and r0["contentBytes"]==len("héllo".encode())

@pytest.mark.parametrize("kw,reason,stop",[
    ({"finish":"length"},"provider_cutoff",False),
    ({"model":"wrong"},"route_mismatch",True),
    ({"provider":"wrong"},"route_mismatch",True),
    ({"completion":8},"usage_overrun",True),
    ({"finish":None,"usage":False,"done":False},"incomplete_wire",False),
    ({"completion":1},"usage_content_conflict",False),
])
def test_non_candidate_does_not_expose_partial_artifact(kw,reason,stop):
    m=load(); c=m.calls["c1"]; a=w.conclude(fold(m,chunks(m,**kw)),m,c)
    assert a.ending==("indeterminate" if reason=="incomplete_wire" else "failed") and a.reason==reason and a.stop_phase==stop
    assert a.visible is a.visible_digest is None
    if reason=="incomplete_wire" or reason=="usage_content_conflict":
        assert a.tokens is a.cost_units is None

def test_unknown_not_zero_and_complete_usage_before_disconnect():
    m=load();c=m.calls["c1"]
    empty=w.conclude(w.initial(c),m,c,fault="connection_lost")
    assert empty.ending=="indeterminate" and empty.tokens is empty.cost_units is None
    a=w.conclude(fold(m,chunks(m,done=False)),m,c,fault="connection_lost")
    assert a.ending=="wire_complete" and a.visible=="héllo"


@pytest.mark.parametrize("usage",[{"completion_tokens":1},{"cost":1e-30}])
def test_partial_positive_usage_even_when_other_fields_missing(usage):
    m=load();c=m.calls["c1"]
    state=fold(m,frame({"usage":usage}))
    a=w.conclude(state,m,c)
    assert a.ending=="indeterminate" and a.tokens is a.cost_units is None and a.visible is None


def test_old_wire_ending_replays_without_new_policy():
    m=load(); c=m.calls["c1"]
    state=fold(m,chunks(m,finish=None,usage=False,done=False))
    assert w.conclude(state,m,c,fault="connection_lost",ending_policy=1).ending=="failed"
    assert w.conclude(state,m,c,fault="connection_lost").ending=="indeterminate"
    assert w.conclude(w.initial(c),m,c,fault="deadline",ending_policy=1).ending=="indeterminate"
    assert w.conclude(w.initial(c),m,c,fault="deadline").ending=="failed"
