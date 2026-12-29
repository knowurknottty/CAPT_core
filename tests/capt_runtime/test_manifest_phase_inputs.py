"""Synthetic replay/input witnesses, no real task bank or token counter."""
import base64
import json
from copy import deepcopy
from dataclasses import asdict

import pytest

from capt_runtime.aggregates import manifest_phase as A
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_phase_inputs import derive_sources,derive_prepared,render_prompt,request_bytes
from capt_runtime.manifest_phase_settlement import canonical_artifact
from capt_runtime.manifest_phase_sources import canonical
from capt_runtime.manifest_phase_wire import initial,ingest,conclude
from test_manifest_execution_contract import candidate,load
from test_manifest_phase_wire import chunks
from test_manifest_phase_settlement import VISIBLE,REPORT

TASK="Synthetic scheduling problem, café"; COVERED=("S1","S3","S6","S8")
TEMPLATES=canonical({"format":"Return JSON. Limit {limit} tokens.",
                     "work_first":"{task}\n{role}{format}",
                     "work_later":"{task}\n{artifact}\n{report}\n{role}{format}",
                     "final":"{task}\n{count}/{valid}/{absent}\n{artifacts}\n{format}"})
ROLES=canonical({str(k):f"synthetic role {k}\n" for k in range(1,5)})
SOURCE_INPUTS=digest(b"synthetic source commitment")
SOURCE_PROMPTS=digest(b"synthetic prompt source commitment")
SETTINGS=canonical({"shared":{"messages":"one user message holding the assembled prompt; no system message, tools or response_format",
    "max_tokens":"the call's max_generated_tokens (reasoning and visible output together)",
    "reasoning":{"effort":"high"},"stream":True,"seed":"not sent",
    "provider":{"allow_fallbacks":False,"require_parameters":True},"client_retries":0,"follow_redirects":False},
    "models":{"DSV41F":{"model":"synthetic/model","provider_order":["fixture/fp8"],
             "max_price_usd_per_million":{"prompt":0.0549,"completion":0.2196},"temperature":1.0,"top_p":1.0}}})
ENC=lambda b:base64.b64encode(b).decode()


def fixture(cell="I4"):
    obj=candidate();obj["phase"]="P1a";row="synthetic-"+cell
    task_hash=digest(json.dumps([TASK,COVERED],separators=(",",":"),ensure_ascii=False).encode())
    obj["rows"]=[dict(row_id=row,task_id="t1",task_sequence=1,row_sequence=1,task_hash=task_hash)]
    width,depth={"I4":(4,2),"I1":(1,8),"SL":(1,1)}[cell]
    prototype=obj["calls"][0];calls=[];seq=0
    def call(i,k,step,wave,parents,fallbacks,**kw):
        nonlocal seq
        seq+=1
        return dict(prototype,invocation_id=i,row_id=row,call_sequence=seq,chain_index=k,step=step,wave=wave,
            parents=parents,fallbacks=fallbacks,reissues=[i+"-R1",i+"-R2"],input_tokens=2000,overhead_tokens=500,
            generated_tokens=7500,max_visible_artifact=1500,max_cost_units=10000*2196,**kw)
    for step in range(1,depth+1):
        for k in range(1,width+1):
            prior=[f"c{k}s{j}" for j in range(step-1,0,-1)]
            calls.append(call(f"c{k}s{step}",k,step,step,prior[:1],prior[1:]))
    order=[3,1,4,2] if width==4 else [1]
    calls.append(call("final",0,1,depth+1,[f"c{k}s{depth}" for k in order],
                      [f"c{k}s{s}" for k in order for s in range(depth-1,0,-1)],
                      call_role="finalizer",role_id="finalizer",artifact_order=[f"C{k}" for k in order]))
    obj.update(calls=calls,logical_ceiling=len(calls),attempt_ceiling=3*len(calls),
               token_ceiling=10000*len(calls),cost_ceiling_units=10000*2196*len(calls),
               max_open_tasks=1,max_open_calls=min(8,len(calls)),
               compiler_hash=digest(canonical({"p1a_inputs.py":SOURCE_INPUTS,"manhattan_prompts.py":SOURCE_PROMPTS,
                    "prompt-templates.json":digest(TEMPLATES),"role-texts.json":digest(ROLES)})),
               route_hash=digest(canonical({"model_key":"DSV41F","settings":digest(SETTINGS)})))
    for c in calls:
        c["derivation_hash"]=digest(canonical({"task_hash":task_hash,"compiler_hash":obj["compiler_hash"],
                                               "call":{k:v for k,v in c.items() if k!="derivation_hash"}}))
    return load(obj)


def state(m):
    return dict(grantId="g",attempts={},wires={},wireCandidates={},paused=False,pauseReason=None,lastEpoch=1,
                liability={"tokens":0,"cost_units":0})


def add_fact(m,s,i,ending,monkeypatch):
    monkeypatch.setattr(A,"project",lambda s:m)
    if ending=="failed":
        s["attempts"][i]=asdict(A.Attempt("failed",1,1,digest(i.encode()),None,None))
    else:
        c=m.calls[m.attempts[i]]
        w=ingest(initial(c),chunks(m,content=VISIBLE),1)
        s["wires"][i]=w;s["wireCandidates"][i]=asdict(conclude(w,m,c))
        s["attempts"][i]=asdict(A.Attempt("started",1))
        s["liability"]=asdict(A.liability(m,A.attempts(s),s["wires"]))
        s=A.reduce_event(s,dict(eventType="ManifestPhaseValidationObserved",grantId="g",attemptId=i,nowEpoch=1,
                               visibleDigest=digest(VISIBLE.encode()),validatorDigest=m.validator_hash,
                               tokenizerDigest=m.tokenizer_hash,status="valid",artifactDigest=digest(canonical_artifact(VISIBLE).encode()),
                               artifactTokens=12))
        s=A.reduce_event(s,dict(eventType="ManifestPhaseArtifactSettled",grantId="g",attemptId=i,nowEpoch=1,
                               artifactDigest=digest(canonical_artifact(VISIBLE).encode()),taskText=TASK,covered=list(COVERED),
                               report=REPORT,fault=None))
    s["liability"]=asdict(A.liability(m,A.attempts(s),s["wires"]))
    return s


def test_nearest_fallback_and_absent_order(monkeypatch):
    m=fixture();s=state(m)
    for i,end in (("c1s2","failed"),("c1s1","valid"),("c2s2","failed"),("c2s1","failed"),
                  ("c3s2","valid"),("c4s2","valid")):
        s=add_fact(m,s,i,end,monkeypatch)
    call,facts,chosen,used,absent,receipts=derive_sources(m,s,"final",TASK,COVERED)
    assert used==("c3s2","c1s1","c4s2") and absent==(2,)
    assert list(chosen)==[3,1,4,2]
    assert set(facts)=={"c3s2","c1s2","c1s1","c4s2","c2s2","c2s1"}
    assert "c3s1" not in facts and receipts["c1s1"]["attemptId"]=="c1s1"
    text=render_prompt(call,TASK,facts,chosen,TEMPLATES,ROLES)
    assert text.index("Answer C3:")<text.index("Answer C1:")<text.index("Answer C4:")<text.index("Answer C2:\nABSENT")
    corrupt=deepcopy(s);corrupt["checks"]["c3s2"]["report"]=REPORT.replace("S1 pass","S1 fail")
    with pytest.raises(ManifestDenied,match="RECEIPT"):
        derive_sources(m,corrupt,"final",TASK,COVERED)
    del s["attempts"]["c1s2"]
    with pytest.raises(ManifestDenied,match="UNSETTLED"):
        derive_sources(m,s,"final",TASK,COVERED)


def test_deep_fallback_and_task_only(monkeypatch):
    m=fixture("I1");s=state(m)
    s=add_fact(m,s,"c1s1","failed",monkeypatch)
    call,facts,chosen,used,absent,_=derive_sources(m,s,"c1s2",TASK,COVERED)
    assert used==absent==() and render_prompt(call,TASK,facts,chosen,TEMPLATES,ROLES).startswith(TASK)
    s=add_fact(m,s,"c1s2","valid",monkeypatch)
    s=add_fact(m,s,"c1s3","failed",monkeypatch)
    s=add_fact(m,s,"c1s4","failed",monkeypatch)
    _,facts,_,used,_,_=derive_sources(m,s,"c1s5",TASK,COVERED)
    assert used==("c1s2",) and set(facts)=={"c1s4","c1s3","c1s2"}
    with pytest.raises(ManifestDenied,match="TASK_HASH"):
        derive_sources(m,s,"c1s5",TASK+" changed",COVERED)


def test_prepared_request_digest_and_start_binding(monkeypatch):
    m=fixture("SL");s=state(m)
    monkeypatch.setattr(A,"project",lambda s:m)
    i="c1s1"
    s["attempts"][i]=asdict(A.Attempt("reserved",1));s["liability"]=asdict(A.liability(m,A.attempts(s)))
    call,facts,chosen,used,absent,_=derive_sources(m,s,i,TASK,COVERED)
    prompt=render_prompt(call,TASK,facts,chosen,TEMPLATES,ROLES)
    body=request_bytes(m,call,prompt,"DSV41F",SETTINGS)
    # Hypothetical replay receipt only; not a count from an installed tokenizer.
    event=dict(eventType="ManifestPhasePromptPrepared",grantId="g",attemptId=i,nowEpoch=2,
               taskText=TASK,covered=list(COVERED),modelKey="DSV41F",inputsDigest=SOURCE_INPUTS,promptsDigest=SOURCE_PROMPTS,
               templatesBase64=ENC(TEMPLATES),rolesBase64=ENC(ROLES),settingsBase64=ENC(SETTINGS),
               promptDigest=digest(prompt.encode()),requestDigest=digest(body),promptTokens=45,used=[],absent=[])
    assert derive_prepared(m,s,event)["requestBase64"]==ENC(body)
    for change,match in [({"requestDigest":digest(b"wrong")},"PROMPT_BINDING"),
                         ({"inputsDigest":digest(b"wrong")},"COMPILER"),
                         ({"promptTokens":2001},"INTEGER"),
                         ({"used":["bogus"]},"SELECTION")]:
        with pytest.raises(ManifestDenied,match=match):derive_prepared(m,s,event|change)
    t=A.reduce_event(s,event)
    start=dict(eventType="ManifestPhaseStarted",grantId="g",attemptId=i,nowEpoch=3)
    with pytest.raises(ManifestDenied,match="START_BINDING"):A.reduce_event(t,start)
    with pytest.raises(ManifestDenied,match="START_BINDING"):
        A.reduce_event(t,start|{"preparedRequestDigest":digest(b"wrong")})
    start=A.reduce_event(t,start|{"preparedRequestDigest":digest(body)})
    assert start["attempts"][i]["state"]=="started" and start["fixtureRequests"][i]==digest(body)
    assert start["liability"]==s["liability"] and i in start["wires"]
