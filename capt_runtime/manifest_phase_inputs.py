"""Derive a P1a prompt/request from authoritative settled attempt facts.

No tokenizer execution, provider effects or caller-supplied parent text.
The host independently executes the pinned compiler; the reducer repeats
the deterministic rendering and request binding without executing host code.
"""
import base64
import json
from dataclasses import asdict
from decimal import Decimal

from .contracts import canonical_json
from .manifest_execution_contract import _require, _string, _integer, _SHA, digest
from .manifest_phase_sources import canonical, verify_task, verify_route, verify_derivations, _json_object
from .manifest_phase_settlement import canonical_artifact, artifact_receipt, check_receipt
from .manifest_execution_admission import REISSUABLE
from .manifest_route_probe import _json, _positive_decimal, UNITS_PER_USD

CELLS={"SL":(1,1),"I1":(1,8),"I2":(2,4),"I4":(4,2),"I8":(8,1),"D4":(4,2)}


def derive_sources(m,state,attempt_id,task,covered):
    """Return only the failed steps traversed and the nearest eligible valid ones."""
    _require(m.phase=="P1a" and attempt_id in m.attempts,"MEA_INPUT_SCOPE")
    call=m.calls[m.attempts[attempt_id]]
    verify_task(m,call.row_id,text=task,covered=covered)
    row=[c for c in m.calls.values() if c.row_id==call.row_id]
    cell=call.row_id.rsplit("-",1)[-1]
    _require(cell in CELLS,"MEA_INPUT_DESIGN")
    width,depth=CELLS[cell]
    work={(c.chain_index,c.step):c for c in row if c.call_role=="work"}
    finals=[c for c in row if c.call_role=="finalizer"]
    _require(set(work)=={(k,s) for k in range(1,width+1) for s in range(1,depth+1)}
             and len(finals)==1 and len(row)==width*depth+1,"MEA_INPUT_DESIGN")
    _require(all(c.role_id==(f"D4-role-{c.chain_index}" if cell=="D4" else "generic")
                 for c in work.values()) and finals[0].role_id=="finalizer","MEA_INPUT_ROLE")
    if call.call_role=="work":
        groups={call.chain_index:[work[call.chain_index,s] for s in range(call.step-1,0,-1)]}
    else:
        _require(set(call.artifact_order)=={f"C{k}" for k in range(1,width+1)},"MEA_INPUT_ORDER")
        groups={int(k[1:]):[work[int(k[1:]),s] for s in range(depth,0,-1)] for k in call.artifact_order}
    _require(call.parents==tuple(g[0].invocation_id for g in groups.values() if g)
             and call.fallbacks==tuple(c.invocation_id for g in groups.values() for c in g[1:]),"MEA_INPUT_ANCESTRY")
    facts={};chosen={};source_receipts={}
    for k,group in groups.items():
        chosen[k]=None
        for c in group:
            ids=(c.invocation_id,*c.reissues)
            history=[i for i in ids if i in state["attempts"]]
            _require(bool(history) and history==list(ids[:len(history)]),"MEA_INPUT_UNSETTLED")
            for earlier in history[:-1]:
                a=state["attempts"][earlier]
                _require(a["state"] in REISSUABLE and a["reported_tokens"]==a["reported_cost_units"]==0,
                         "MEA_INPUT_REISSUE_HISTORY")
            i=history[-1];a=state["attempts"][i];inv=c.invocation_id
            _require(a["state"] in {"failed","succeeded"},"MEA_INPUT_UNSETTLED")
            if a["state"]=="failed":
                facts[inv]={"state":"failed","artifact":None,"report":None}
                continue
            v=state.get("validations",{}).get(i,{})
            settled=state.get("settlements",{}).get(i)
            checker=state.get("checks",{}).get(i,{})
            wire=state.get("wireCandidates",{}).get(i,{})
            _require(v.get("status")=="valid" and settled is not None and checker.get("fault") is None
                     and type(checker.get("report")) is str and wire.get("ending")=="wire_complete",
                     "MEA_INPUT_MISSING_RECEIPT")
            visible=wire["visible"];artifact=canonical_artifact(visible)
            receipt=artifact_receipt(m,attempt_id=i,visible=visible,artifact=artifact,counted_tokens=v["artifactTokens"])
            checked=check_receipt(m,receipt=receipt,visible=visible,artifact=artifact,
                                  task_text=task,covered=covered,report=checker["report"])
            _require(v["receipt"]==settled["artifactReceipt"]==asdict(receipt)
                     and checker["receipt"]==settled["checkReceipt"]==asdict(checked)
                     and a["evidence_hash"]==digest(canonical_json(settled).encode()),"MEA_INPUT_RECEIPT")
            facts[inv]={"state":"valid","artifact":artifact,"report":checker["report"]}
            source_receipts[inv]={"attemptId":i,"settlementDigest":a["evidence_hash"]}
            chosen[k]=inv
            break
    used=tuple(i for i in chosen.values() if i is not None)
    absent=tuple(k for k,i in chosen.items() if i is None) if call.call_role=="finalizer" else ()
    _require(call.call_role!="finalizer" or bool(used),"MEA_INPUT_FINALIZER_NOT_REQUIRED")
    return call,facts,chosen,used,absent,source_receipts


def render_prompt(call,task,facts,chosen,templates_raw,roles_raw):
    templates=_json_object(templates_raw);roles=_json_object(roles_raw)
    _require(set(templates)=={"format","work_first","work_later","final"}
             and all(type(t) is str for t in templates.values()),"MEA_INPUT_TEMPLATES")
    form=templates["format"].replace("{limit}",f"{call.generated_tokens:,}")
    try:
        if call.call_role=="work":
            role=roles[str(call.chain_index)] if call.role_id!="generic" else ""
            _require(type(role) is str,"MEA_INPUT_ROLE")
            i=next(iter(chosen.values()))
            if i is None:return templates["work_first"].format(task=task,role=role,format=form)
            return templates["work_later"].format(task=task,artifact=facts[i]["artifact"],
                        report=facts[i]["report"],role=role,format=form)
        blocks=[f"Answer C{k}:\n"+(facts[i]["artifact"]+"\n"+facts[i]["report"] if i is not None else "ABSENT")
                for k,i in chosen.items()]
        valid=sum(i is not None for i in chosen.values())
        return templates["final"].format(count=len(chosen),valid=valid,absent=len(chosen)-valid,
            task=task,artifacts="\n\n".join(blocks),format=form)
    except (KeyError,ValueError,IndexError) as exc:
        from .manifest_execution_contract import ManifestDenied
        raise ManifestDenied("MEA_INPUT_TEMPLATE") from exc


def request_bytes(m,call,prompt,model_key,raw):
    """Match reviewed R0 envelope semantics with P1a call-specific limits."""
    verify_route(m,model_key=model_key,settings=raw)
    obj=_json(raw)
    _require(set(obj)=={"shared","models"} and obj["shared"]=={
        "messages":"one user message holding the assembled prompt; no system message, tools or response_format",
        "max_tokens":"the call's max_generated_tokens (reasoning and visible output together)",
        "reasoning":{"effort":"high"},"stream":True,"seed":"not sent",
        "provider":{"allow_fallbacks":False,"require_parameters":True},
        "client_retries":0,"follow_redirects":False},"MEA_INPUT_SETTINGS")
    model=obj["models"][model_key]
    required={"model","provider_order","max_price_usd_per_million","temperature","top_p"}
    _require(required<=model.keys()<=required|{"top_k"},"MEA_INPUT_SETTINGS")
    prices=model["max_price_usd_per_million"]
    _require(type(prices) is dict and set(prices)=={"prompt","completion"},"MEA_INPUT_PRICES")
    inp,out=(_positive_decimal(prices[k]) for k in ("prompt","completion"))
    rate=out*UNITS_PER_USD/1_000_000
    _require(out>=inp and rate==rate.to_integral_value() and call.max_cost_units==call.token_limit*int(rate),
             "MEA_INPUT_COST_BOUND")
    sampling={}
    for k,lim in (("temperature",2),("top_p",1)):
        v=model[k];_require(type(v) in (Decimal,int) and 0<=v<=lim,"MEA_INPUT_SAMPLING")
        sampling[k]=float(v)
    if "top_k" in model:sampling["top_k"]=_integer(model["top_k"],1)
    return canonical({"model":m.model,"messages":[{"role":"user","content":prompt}],
        "max_tokens":call.generated_tokens,"reasoning":{"effort":"high"},"stream":True,
        "provider":{"order":[m.endpoint],"only":[m.endpoint],"allow_fallbacks":False,"require_parameters":True,
                    "max_price":{"prompt":float(inp),"completion":float(out)}},**sampling})


def decode_source(value):
    from .manifest_execution_contract import ManifestDenied
    try:raw=base64.b64decode(value,validate=True)
    except (ValueError,TypeError) as exc:raise ManifestDenied("MEA_INPUT_ENCODING") from exc
    _require(base64.b64encode(raw).decode()==value,"MEA_INPUT_ENCODING")
    return raw


def derive_prepared(m,state,event):
    """Recompute the signed compiler bindings, selection, prompt and request."""
    _require(type(event["covered"]) is list,"MEA_SOURCE_TASK_FIELDS")
    task=event["taskText"];covered=tuple(event["covered"]);attempt=event["attemptId"]
    templates,roles,settings=(decode_source(event[k]) for k in ("templatesBase64","rolesBase64","settingsBase64"))
    files={"p1a_inputs.py":_string(event["inputsDigest"],_SHA),
           "manhattan_prompts.py":_string(event["promptsDigest"],_SHA),
           "prompt-templates.json":digest(templates),"role-texts.json":digest(roles)}
    _require(digest(canonical(files))==m.compiler_hash,"MEA_SOURCE_COMPILER")
    verify_derivations(m)
    call,facts,chosen,used,absent,source_receipts=derive_sources(m,state,attempt,task,covered)
    prompt=render_prompt(call,task,facts,chosen,templates,roles)
    body=request_bytes(m,call,prompt,event["modelKey"],settings)
    count=_integer(event["promptTokens"],1,call.input_tokens)
    _require(event["used"]==list(used) and event["absent"]==list(absent),"MEA_INPUT_SELECTION")
    _require(event["promptDigest"]==digest(prompt.encode()) and event["requestDigest"]==digest(body),
             "MEA_INPUT_PROMPT_BINDING")
    return {"promptDigest":event["promptDigest"],"requestDigest":event["requestDigest"],
            "promptTokens":count,"used":list(used),"absent":list(absent),"sources":source_receipts,
            "requestBase64":base64.b64encode(body).decode(),"compilerDigest":m.compiler_hash,
            "tokenizerDigest":m.tokenizer_hash,"routeDigest":m.route_hash,"epoch":event["nowEpoch"]}
