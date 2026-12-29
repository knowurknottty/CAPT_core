"""Invoke the exact committed prompt compiler and tokenizer, without dispatch."""
import base64
import json
import os
import subprocess
import sys
from dataclasses import asdict

from .manifest_execution_contract import ManifestDenied, _require, digest
from .manifest_phase_sources import verify_compiler, verify_derivations
from .manifest_validation_host import PinnedValidationHost, _root_file
from .manifest_phase_inputs import derive_sources, render_prompt, request_bytes

_WORKER=r'''
import importlib.metadata,json,sys,types
job=json.load(sys.stdin)
def load(name,file,text):
    mod=types.ModuleType(name);mod.__file__=file;sys.modules[name]=mod
    exec(compile(text,file,"exec"),mod.__dict__)
    return mod
root=job["root"]
load("manhattan_validator",root+"/phase0/manhattan_validator.py",job["validator"])
load("manhattan_prompts",root+"/phase0/manhattan_prompts.py",job["prompts"])
builder=load("p1a_inputs",root+"/p1a-parts/p1a_inputs.py",job["inputs"])
t=load("manhattan_tokens",root+"/phase0/manhattan_tokens.py",job["tokens"])
for name,version in (("tokenizers","0.23.3"),("tiktoken","0.14.0"),("regex","2026.12.31")):
    if importlib.metadata.version(name)!=version:raise RuntimeError("pinned dependency mismatch")
counter=t.counter(job["model"])
if counter(t.REFERENCE)!={"DSV41F":25,"GLM53F":26,"QW35B":32}[job["model"]]:
    raise RuntimeError("reference count mismatch")
calls={}
for i,c in job["calls"].items():
    for k in ("parents","fallbacks","artifact_order","reissues"):c[k]=tuple(c[k])
    calls[i]=types.SimpleNamespace(**c)
result=builder.build(calls[job["invocation"]],calls,job["task"],tuple(job["covered"]),
                     {i:builder.Source(**f) for i,f in job["facts"].items()},counter)
print(json.dumps({"text":result.text,"tokens":result.tokens,"used":result.used,"absent":result.absent},ensure_ascii=True))
'''


def prepare_prompt(host,m,state,attempt_id,task,covered):
    _require(type(host) is PinnedValidationHost,"MEA_PROMPT_HOST_NOT_CONFIGURED")
    val,settings,module=host.source_bundle(m)
    root=host.root
    try:
        compiler={n:_root_file(root/folder/n) for folder,n in (
            ("p1a-parts","p1a_inputs.py"),("phase0","manhattan_prompts.py"),
            ("phase0","prompt-templates.json"),("phase0","role-texts.json"))}
    except OSError as exc:raise ManifestDenied("MEA_INPUT_SOURCE_UNAVAILABLE") from exc
    verify_compiler(m,compiler);verify_derivations(m)
    call,facts,chosen,used,absent,_=derive_sources(m,state,attempt_id,task,covered)
    text=render_prompt(call,task,facts,chosen,compiler["prompt-templates.json"],compiler["role-texts.json"])
    body=request_bytes(m,call,text,host.model_key,settings)
    # Only this row's manifest records and selected/failed ancestor facts
    # enter the child. No answer bank or other row's text.
    job={"root":str(root),"model":host.model_key,"validator":val["manhattan_validator.py"].decode(),
         "prompts":compiler["manhattan_prompts.py"].decode(),"inputs":compiler["p1a_inputs.py"].decode(),
         "tokens":module.decode(),"calls":{c.invocation_id:asdict(c) for c in m.calls.values() if c.row_id==call.row_id},
         "invocation":call.invocation_id,"task":task,"covered":covered,"facts":facts}
    try:
        result=subprocess.run([sys.executable,"-I","-B","-c",_WORKER],input=json.dumps(job,ensure_ascii=True),
                              text=True,encoding="utf-8",env={"PATH":os.defpath},cwd="/",
                              capture_output=True,timeout=60,check=False)
    except (OSError,subprocess.TimeoutExpired) as exc:raise ManifestDenied("MEA_PROMPT_WORKER_UNAVAILABLE") from exc
    _require(result.returncode==0 and len(result.stdout)<=512*1024,"MEA_PROMPT_WORKER_FAILED")
    try:out=json.loads(result.stdout)
    except (ValueError,RecursionError) as exc:raise ManifestDenied("MEA_PROMPT_WORKER_RESPONSE") from exc
    _require(type(out) is dict and set(out)=={"text","tokens","used","absent"}
             and out["text"]==text and out["used"]==list(used) and out["absent"]==list(absent)
             and type(out["tokens"]) is int and 0<out["tokens"]<=call.input_tokens,"MEA_PROMPT_WORKER_DISAGREEMENT")
    enc=lambda b:base64.b64encode(b).decode()
    return dict(taskText=task,covered=list(covered),modelKey=host.model_key,
                inputsDigest=digest(compiler["p1a_inputs.py"]),promptsDigest=digest(compiler["manhattan_prompts.py"]),
                templatesBase64=enc(compiler["prompt-templates.json"]),rolesBase64=enc(compiler["role-texts.json"]),
                settingsBase64=enc(settings),promptDigest=digest(text.encode()),requestDigest=digest(body),
                promptTokens=out["tokens"],used=list(used),absent=list(absent))
