#!/usr/bin/env python3
"""Opt-in synthetic P1a positive-path witness, not a live study runner.

--plan-only verifies exact source-only bytes and constructs a synthetic
manifest without running a worker. The actual run demands Linux, pinned
packages, immutable source custody, a distinct-UID synthetic checker,
and an explicitly allocated, empty scratch destination. No setup, provider
credential, protected task, study checker, or external network is used.
"""
import argparse
import base64
import csv
import io
from contextlib import closing
from decimal import Decimal
import hashlib
import importlib.metadata
import json
import os
from pathlib import Path
import runpy
import subprocess
import sys
import threading

ROOT=Path(__file__).resolve().parent.parent
sys.path[:0]=[str(ROOT),str(ROOT/"tests/capt_runtime"),str(ROOT/"scripts")]
from capt_runtime.aggregates.manifest_phase import project,stream_id
from capt_runtime.manifest_execution_contract import digest,load_manifest,ManifestDenied
from capt_runtime.manifest_phase_sources import canonical,verify_compiler,verify_validator,verify_derivations,verify_route
from capt_runtime.manifest_phase_runner import ManifestPhaseRunner,GOVERNANCE_STEPS
from capt_runtime.manifest_route_probe import UNITS_PER_USD
from capt_runtime.manifest_validation_host import PinnedValidationHost,PinnedCheckerHost
from capt_runtime.offline_probe_http import OfflineHTTPRequest,OfflineGenerationLookup,lookup_frame,request_header
from capt_runtime.replay import full_replay
from capt_runtime.store import EventStore
from test_manifest_phase_runtime import provision,issue,attach,ACTOR,GOV
from test_manifest_execution_contract import candidate
from test_manifest_probe_authority import EXPIRES
from test_manifest_https_fixture import contexts
from test_manifest_http_request import IndependentPeer
from test_manifest_phase_wire import frame
from manhattan_p1a_synthetic_checker import TASK,TASK_ID,COVERED,SLOTS,FINAL,offline_namespace

FILES={"compiler":{"p1a_inputs.py":"p1a-parts/p1a_inputs.py","manhattan_prompts.py":"phase0/manhattan_prompts.py",
    "prompt-templates.json":"phase0/prompt-templates.json","role-texts.json":"phase0/role-texts.json"},
    "validator":{"p1a_settle.py":"p1a-parts/p1a_settle.py","manhattan_validator.py":"phase0/manhattan_validator.py",
    "public_check_client.py":"p1a-parts/public_check_client.py"}}
EXTRA=("phase0/request-settings.json","phase0/manhattan_tokens.py","tokenizers/PINS.json","spec/SPEC-C7-C15.md")
VERSIONS={"tokenizers":"0.23.3","tiktoken":"0.14.0","regex":"2026.12.31"}
VISIBLE=json.dumps({"answers":{s:(None if s=="S3" else 0 if s=="S6" else 3*int(s[1:])+1) for s in SLOTS},
                    "notes":"synthetic positive qualification, café"},ensure_ascii=False)
REPORT="Public check: S1 pass; S3 blank; S6 fail; S8 pass. Other slots are not checked."


def require(condition,reason):
    if not condition:raise RuntimeError(reason)


def git(*args):return subprocess.check_output(["git","-C",str(ROOT),*args],text=True).strip()


def csv_bytes(rows):
    out=io.StringIO(newline="")
    writer=csv.DictWriter(out,fieldnames=list(rows[0]),lineterminator="\n")
    writer.writeheader();writer.writerows(rows)
    return out.getvalue().encode()


def synthetic_schedule_and_calls(obj):
    """Real deterministic fixture CSV; not the study builder or schedule."""
    row=obj["rows"][0]
    schedule=csv_bytes([dict(row_id=row["row_id"],phase="P1a",task_id=row["task_id"],task_sequence=1,
        row_sequence=1,cell="I1",work_calls=8,final_calls=1,total_calls=9,task_hash=row["task_hash"])])
    calls=csv_bytes([dict(call_sequence=c["call_sequence"],invocation_id=c["invocation_id"],row_id=c["row_id"],
        wave=c["wave"],role=c["call_role"],chain_index=c["chain_index"],step=c["step"],
        parents=json.dumps(c["parents"],separators=(",",":")),fallbacks=json.dumps(c["fallbacks"],separators=(",",":")),
        reissues=json.dumps(c["reissues"],separators=(",",":")),input_tokens=c["input_tokens"],
        overhead_tokens=c["overhead_tokens"],generated_tokens=c["generated_tokens"],
        derivation_hash=c["derivation_hash"],max_cost_units=c["max_cost_units"]) for c in obj["calls"]])
    return schedule,calls


def manifest_plan(root,model_key,commit,tree,register_digest):
    # Do not traverse a task bank or unlisted files. The operator pins the
    # delivered source-only SHA256SUMS itself independently.
    register=(root/"SHA256SUMS").read_bytes()
    require(digest(register)==register_digest,"source register digest mismatch")
    sums={}
    for line in register.decode().splitlines():
        sha,name=line.split(None,1);name=name.removeprefix("./")
        require(name not in sums,"duplicate source register entry")
        sums[name]=sha
    paths=set(EXTRA)|{p for group in FILES.values() for p in group.values()}
    sources={}
    for path in sorted(paths):
        raw=(root/path).read_bytes()
        require(hashlib.sha256(raw).hexdigest()==sums.get(path),"source file mismatch: "+path)
        sources[path]=raw
    compiler={name:sources[p] for name,p in FILES["compiler"].items()}
    val={name:sources[p] for name,p in FILES["validator"].items()}
    checker_digest=digest((ROOT/"scripts/manhattan_p1a_synthetic_checker.py").read_bytes())
    validator_digests={k:digest(v) for k,v in val.items()}
    validator_digests["public check service"]=checker_digest
    settings=sources[EXTRA[0]];model=json.loads(settings,parse_float=Decimal)["models"][model_key]
    pins=sources[EXTRA[2]]
    tokenizer_digests={k:"sha256:"+v for k,v in json.loads(pins)[model_key]["files"].items()}
    # Expected tokenizer file digests come from the independently pinned
    # author register; the real host must verify their actual bytes.
    tokenizer_digests.update({"PINS.json":digest(pins),"manhattan_tokens.py":digest(sources[EXTRA[1]])})
    obj=candidate()
    row="synthetic-qualification-I1"
    task_hash=digest(json.dumps([TASK,COVERED],ensure_ascii=False,separators=(",",":")).encode())
    compiler_hash=digest(canonical({k:digest(v) for k,v in compiler.items()}))
    rate=Decimal(model["max_price_usd_per_million"]["completion"])*UNITS_PER_USD/1_000_000
    require(rate==rate.to_integral_value(),"fractional cost unit")
    calls=[]
    for n in range(1,10):
        i=f"c{n}";final=n==9;parents=[f"c{x}" for x in range(n-1,0,-1)]
        inp=16400 if final else 3800
        c=dict(invocation_id=i,row_id=row,wave=n,parents=parents[:1],fallbacks=parents[1:],
               reissues=[i+"-R1",i+"-R2"],input_tokens=inp,overhead_tokens=500,generated_tokens=7500,
               max_cost_units=(inp+500+7500)*int(rate),execution_seconds=60,call_sequence=n,
               chain_index=0 if final else 1,step=1 if final else n,call_role="finalizer" if final else "work",
               role_id="finalizer" if final else "generic",artifact_order=["C1"] if final else [],max_visible_artifact=1500)
        c["derivation_hash"]=digest(canonical({"task_hash":task_hash,"compiler_hash":compiler_hash,"call":c}))
        calls.append(c)
    obj.update(phase="P1a",code_commit=commit,build_hash=digest((commit+tree).encode()),expires_at_epoch=EXPIRES,
        model=model["model"],endpoint=model["provider_order"][0],precision="fp8",
        compiler_hash=compiler_hash,validator_hash=digest(canonical(validator_digests)),
        tokenizer_hash=digest(canonical(tokenizer_digests)),spec_hash=digest(sources[EXTRA[3]]),
        route_hash=digest(canonical({"model_key":model_key,"settings":digest(settings)})),
        rows=[dict(row_id=row,task_id=TASK_ID,task_sequence=1,row_sequence=1,task_hash=task_hash)],calls=calls,
        logical_ceiling=9,attempt_ceiling=27,token_ceiling=sum(c["input_tokens"]+c["overhead_tokens"]+c["generated_tokens"] for c in calls),
        cost_ceiling_units=sum(c["max_cost_units"] for c in calls),max_open_tasks=1,max_open_calls=1)
    schedule,calls_csv=synthetic_schedule_and_calls(obj)
    obj.update(schedule_hash=digest(schedule),call_list_hash=digest(calls_csv))
    raw=json.dumps(obj,sort_keys=True,separators=(",",":")).encode()
    manifest=load_manifest(raw,expected_digest=digest(raw),running_commit=commit,schedule_bytes=schedule,call_list_bytes=calls_csv)
    verify_compiler(manifest,compiler);verify_validator(manifest,val,checker_service_digest=checker_digest)
    verify_derivations(manifest);verify_route(manifest,model_key=model_key,settings=settings)
    return obj,manifest,checker_digest,schedule,calls_csv


def post(r,st,s,client,server):
    attempt=st.target;m=project(s);receipt=s["preparedRequests"][attempt]
    body=base64.b64decode(receipt["requestBase64"],validate=True)
    gen="gen-qualification-"+attempt
    text="invalid synthetic JSON" if attempt=="c3" else VISIBLE
    n=receipt["promptTokens"];identity={"id":gen,"model":m.model,"provider":m.endpoint}
    raw=frame({**identity,"choices":[{"delta":{"reasoning":"synthetic","content":text},"finish_reason":None}]})
    raw+=frame({**identity,"choices":[{"delta":{},"finish_reason":"stop"}]})
    raw+=frame({**identity,"choices":[],"usage":{"prompt_tokens":n,"completion_tokens":200,"total_tokens":n+200,
        "cost":0.000000001,"completion_tokens_details":{"reasoning_tokens":1}}})+b"data: [DONE]\n\n"
    response=b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: "+gen.encode()+b"\r\n"+f"Content-Length: {len(raw)}\r\n\r\n".encode()+raw
    transport,peer=OfflineHTTPRequest.pair_tls(client);errors=[];received=[]
    def witness():
        try:
            peer.settimeout(5)
            p=IndependentPeer(transport,server.wrap_socket(peer,server_side=True),response);p.join()
            received.append(p.received)
        except BaseException as e:errors.append(e)
        finally:peer.close()
    t=threading.Thread(target=witness,daemon=True);t.start()
    try:r.advance(st,actor=ACTOR,command_id=f"qual-{st.version}",transport=transport)
    finally:t.join(8)
    require(not t.is_alive() and not errors and received==[(request_header(len(body)),body)],"independent POST witness mismatch")


def get(r,st,s,client,server):
    attempt=st.target;gen="gen-qualification-"+attempt
    prompt=s["preparedRequests"][attempt]["promptTokens"]
    data=json.dumps({"data":{"id":gen,"native_tokens_prompt":prompt,"native_tokens_completion":200,"native_tokens_reasoning":1,
        "tokens_prompt":prompt,"tokens_completion":200,"total_cost":0.000000001}}).encode()
    transport,peer=OfflineGenerationLookup.pair_tls(client);received=[];errors=[]
    def witness():
        try:
            peer.settimeout(5)
            with server.wrap_socket(peer,server_side=True) as sock,sock.makefile("rb") as reader:
                lines=[]
                while True:
                    line=reader.readline(1024);require(bool(line),"missing GET")
                    lines.append(line)
                    if line==b"\r\n":break
                received.append(b"".join(lines))
                sock.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(data)}\r\n\r\n".encode()+data)
        except BaseException as e:errors.append(e)
        finally:peer.close()
    t=threading.Thread(target=witness,daemon=True);t.start()
    try:r.advance(st,actor=ACTOR,command_id=f"qual-{st.version}",transport=transport)
    finally:t.join(8)
    require(not t.is_alive() and not errors and received==[lookup_frame(gen)],"independent GET witness mismatch")


def execute(args,obj,manifest,checker_digest,schedule,calls_csv):
    require(sys.platform.startswith("linux") and os.geteuid()!=0 and args.checker_uid and args.checker_uid!=os.geteuid(),
            "distinct non-root Linux checker identity required")
    namespace=offline_namespace()
    require(not any(k in os.environ for k in ("OPENROUTER_API_KEY","OPENAI_API_KEY","ANTHROPIC_API_KEY","CAPT_STATE_KEY_B64")),
            "credential environment present; refuse synthetic qualification")
    require(args.scratch is not None and args.checker_socket is not None,"scratch and checker socket required")
    for package,version in VERSIONS.items():
        require(importlib.metadata.version(package)==version,"dependency pin mismatch: "+package)
    host=PinnedValidationHost(args.source_root,args.model,checker_digest)
    host.source_bundle(manifest) # root custody and actual tokenizer bytes, before scratch changes
    checker=PinnedCheckerHost(host,args.checker_socket,args.checker_uid)
    d=args.scratch
    require(d.is_absolute() and d==d.resolve() and not d.exists() and d.parent.stat().st_uid==os.geteuid(),
            "new scratch directory under execution UID-owned parent required")
    d.mkdir(mode=0o700)
    (d/"synthetic-schedule.csv").write_bytes(schedule)
    (d/"synthetic-calls.csv").write_bytes(calls_csv)
    (d/"synthetic-manifest.json").write_bytes(json.dumps(obj,sort_keys=True,separators=(",",":")).encode())
    key=os.urandom(32);kp=d/"synthetic-state-key"
    with os.fdopen(os.open(kp,os.O_CREAT|os.O_EXCL|os.O_WRONLY,0o600),"wb") as f:f.write(key)
    client,server,_=contexts(d)
    seen=[]
    with closing(EventStore(str(d/"qualification.sqlite"),explicit_state_key=key)) as store:
        svc,_,i,g,opts=provision(store,manifest_obj=obj,running_commit=manifest.code_commit,
            validation_host=host,checker_host=checker,pool_tokens=manifest.token_ceiling,pool_cost=manifest.cost_ceiling_units,
            schedule_bytes=schedule,call_list_bytes=calls_csv)
        issue(svc,i,g,opts);rt=attach(svc,g,opts)
        sid=stream_id(g["grantId"]);r=ManifestPhaseRunner(rt,g["grantId"])
        for _ in range(100):
            st=r.plan();seen.append((st.action,st.target))
            if st.action=="done":break
            require(st.action not in {"wait","blocked"},"runner stalled: "+str(st))
            s=store.require_state(sid)
            if st.action=="dispatch":post(r,st,s,client,server)
            elif st.action=="reconcile_cost":get(r,st,s,client,server)
            else:
                task=st.action=="prepare" or (st.action=="settle" and st.target!=FINAL)
                r.advance(st,actor=GOV if st.action in GOVERNANCE_STEPS else ACTOR,command_id=f"qual-{st.version}",
                    **({"task_text":TASK,"covered":COVERED} if task else {}))
        else:raise RuntimeError("runner step bound")
        s=store.require_state(sid)
        require(s["closed"]["ending"]=="complete","phase not complete")
        require(s["attempts"]["c3"]["state"]=="failed" and s["validations"]["c3"]["status"]=="invalid","invalid artifact not failed")
        for n in (1,2,4,5,6,7,8,9):
            c=f"c{n}";require(s["attempts"][c]["state"]=="succeeded","not succeeded "+c)
            require(s["validations"][c]["artifactTokens"]>0,"missing real tokenizer count")
            if n!=9:require(s["checks"][c]["report"]==REPORT,"checker report mismatch")
        require("c9" not in s["checks"],"finalizer checked")
        require(s["preparedRequests"]["c4"]["used"]==["c2"],"nearest valid fallback not used")
        require(s["liability"]=={"tokens":manifest.token_ceiling,"cost_units":90},"account projection mismatch")
        require(full_replay(store).aggregates[sid]==s,"replay mismatch")
        # Check actual distinct-UID service idempotence and finalizer refusal.
        art=s["wireCandidates"]["c1"]["visible"]
        from capt_runtime.manifest_phase_settlement import canonical_artifact
        art=canonical_artifact(art)
        require(checker.ask(manifest,"c1",TASK_ID,art)=={"report":REPORT,"fault":None},"checker repeat mismatch")
        changed=canonical_artifact(VISIBLE.replace("café","changed"))
        require(checker.ask(manifest,"c1",TASK_ID,changed)["fault"]=="call_already_checked","checker accepted changed artifact")
        require(checker.ask(manifest,"c9",TASK_ID,art)["fault"]=="finalizers_get_no_report","checker accepted finalizer")
        expected=s
    with closing(EventStore(str(d/"qualification.sqlite"),explicit_state_key=key)) as store:
        require(full_replay(store).aggregates[sid]==expected,"reopen replay mismatch")
    print(json.dumps({"kind":"positive_fixture_pass","commit":manifest.code_commit,"model":args.model,
        "steps":seen,"manifestDigest":manifest.manifest_hash,"checkerUid":args.checker_uid,"executorUid":os.geteuid(),
        "liability":expected["liability"],"dispositions":expected["closed"]["logicalDispositions"],"networkNamespace":namespace},sort_keys=True))


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--source-root",type=Path,required=True)
    p.add_argument("--source-register-digest",required=True)
    p.add_argument("--model",choices=tuple(("DSV41F","GLM53F","QW35B")),default="DSV41F")
    p.add_argument("--plan-only",action="store_true")
    p.add_argument("--checker-socket",type=Path);p.add_argument("--checker-uid",type=int);p.add_argument("--scratch",type=Path)
    args=p.parse_args()
    require(not git("status","--porcelain"),"clean exact checkout required")
    commit,tree=git("rev-parse","HEAD"),git("rev-parse","HEAD^{tree}")
    obj,m,checker_digest,schedule,calls_csv=manifest_plan(args.source_root,args.model,commit,tree,args.source_register_digest)
    if args.plan_only:
        # This is an ephemeral synthetic approval, not Capt's grant.
        # Check the same signed manifest/CSV envelope and initial projection
        # used by execute(), without creating files or opening a host peer.
        with closing(EventStore(":memory:")) as store:
            svc,_,i,g,opts=provision(store,manifest_obj=obj,running_commit=commit,
                pool_tokens=m.token_ceiling,pool_cost=m.cost_ceiling_units,
                schedule_bytes=schedule,call_list_bytes=calls_csv)
            issue(svc,i,g,opts);rt=attach(svc,g,opts)
            sid=stream_id(g["grantId"])
            require(full_replay(store).aggregates[sid]==store.require_state(sid),"plan replay mismatch")
            step=ManifestPhaseRunner(rt,g["grantId"]).plan()
            require((step.action,step.target)==("reserve","c1"),"initial plan mismatch")
        print(json.dumps({"kind":"source_plan_only","commit":commit,"tree":tree,"model":args.model,
            "manifestDigest":m.manifest_hash,"checkerDigest":checker_digest,"logicalCalls":len(m.calls),
            "tokenCeiling":m.token_ceiling,"costCeiling":m.cost_ceiling_units,"syntheticGrantReplay":"pass","positiveHostTest":"not_run"},sort_keys=True))
        return
    runpy.run_path(str(ROOT/"scripts/manhattan_loopback_guard.py"))
    execute(args,obj,m,checker_digest,schedule,calls_csv)


if __name__=="__main__":main()
