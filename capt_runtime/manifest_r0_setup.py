"""Operator-only, offline preparation and detached verification of exact R0 approval.

Preparation and verification create no ledger state. The separately invoked
initialization action requires a valid signature and never dispatches a call.
All three J13 policies and source pins
must come from the separately reviewed source packet; the selected phase
must be a native 99-call study route. Account ceilings are not grants.
"""
from __future__ import annotations

import argparse
import base64
from dataclasses import dataclass
import json
import os
import re
from pathlib import Path
import time
from contextlib import closing

from . import commands
from .contracts import canonical_json
from .manifest_probe_authority import PROVIDER_CAPABILITY, utc_timestamp
from .manifest_provider_authority import OPERATION, SCOPE, CONDITIONS, provider_commitment, provider_proof_commitment
from .manifest_provider_service import MARKER, exclusive_provider_state, _verified_snapshots, open_provider_store, load_supervisor, _read_private
from .aggregates.offline_probe import STREAM, account_liability, _account_fenced, project
from .manifest_probe_ipc import _private_path, require_distinct_identity
from .manifest_provider_transport import register_service_credential
from .services import RuntimeService
from .store import EventStore

from .manifest_execution_contract import ManifestDenied, _require, _unique_object, _integer, digest
from .manifest_external_approval import ApprovalContext, ApprovalVerifier, approval_message
from .manifest_prompt_counts import CountPolicy, build_count_binding
from .manifest_provider_authority import R0_APPROVED_MODEL_NAMES, provider_manifest_bytes
from .manifest_provider_service import verify_running_source
from .manifest_route_probe import compile_probe_plan

FILES = {"calls": "r0-calls.csv", "prompts": "r0-prompts.jsonl"}
FIELDS = {"code_commit", "manifest_id", "grant_id", "actor_id", "account_identity",
          "credential_name", "not_before_epoch", "expires_at_epoch", "operator_key_digest",
          "model_key", "routes", "source_hashes", "account_token_limit", "account_cost_limit"}
ROUTE_FIELDS = {"model_id", "provider_name", "precision", "count_policy"}


@dataclass(frozen=True)
class Prepared:
    context: ApprovalContext
    message: bytes
    account_tokens: int
    account_cost: int
    options: dict


def prepare(config, sources, public_key):
    _require(type(config) is dict and set(config) == FIELDS, "R0_SETUP_CONFIG")
    for name in ("account_identity","credential_name"):
        _require(type(config[name]) is str and re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}",config[name]) is not None,
                 "R0_SETUP_CREDENTIAL_BINDING")
    _require(type(sources) is dict and set(sources) == {"models", "settings", "counts"}
             == set(config["source_hashes"]), "R0_SETUP_SOURCES")
    for k in ("settings", "counts"):
        _require(type(sources[k]) is bytes and digest(sources[k]) == config["source_hashes"][k],
                 "R0_SETUP_SOURCE_PIN")
    verifier = ApprovalVerifier(trusted_public_key=public_key,
                                expected_key_digest=config["operator_key_digest"])
    routes = config["routes"]
    _require(type(routes) is dict and len(routes) == len(R0_APPROVED_MODEL_NAMES)
             and all(type(x) is dict and set(x) == ROUTE_FIELDS for x in routes.values())
             and {x["model_id"] for x in routes.values()} == set(R0_APPROVED_MODEL_NAMES),
             "R0_SETUP_ROUTES")
    _require(set(routes) == set(sources["models"]) == set(config["source_hashes"]["models"]),
             "R0_SETUP_SOURCE_MODELS")
    plans, policies = {}, {}
    for model_key, route in routes.items():
        model_id = route["model_id"]
        model_sources = sources["models"][model_key]
        pins = config["source_hashes"]["models"][model_key]
        _require(set(model_sources) == set(pins) == set(FILES), "R0_SETUP_SOURCE_FIELDS")
        for name, data in model_sources.items():
            _require(type(data) is bytes and digest(data) == pins[name],
                     "R0_SETUP_SOURCE_PIN")
        plan = compile_probe_plan(
            call_bytes=model_sources["calls"], prompt_bytes=model_sources["prompts"],
            settings_bytes=sources["settings"], expected_call_hash=pins["calls"],
            expected_prompt_hash=pins["prompts"],
            expected_settings_hash=config["source_hashes"]["settings"], model_key=model_key,
            provider_name=route["provider_name"], expected_precision=route["precision"],
            accepted_model_names=(model_id, R0_APPROVED_MODEL_NAMES[model_id]))
        _require(plan.model == model_id and len(plan.calls) == 99, "R0_SETUP_PLAN")
        plans[model_key] = plan
        policies[model_key] = CountPolicy(**route["count_policy"])
    k = config["model_key"]
    _require(k in plans, "R0_SETUP_SELECTED_MODEL")
    plan = plans[k]
    # One account budget for the full R0 297-call experiment. No headroom
    # for unnamed phases and no grant for either unselected route.
    tokens = sum(x.token_ceiling for x in plans.values())
    cost = sum(x.cost_ceiling_units for x in plans.values())
    _require(_integer(config["account_token_limit"], 1) == tokens
             and _integer(config["account_cost_limit"], 1) == cost,
             "R0_SETUP_ACCOUNT_LIMIT")
    binding = build_count_binding(sources["counts"], expected_digest=config["source_hashes"]["counts"],
                                  plans=plans, policies=policies, model_key=k)
    # Bind the complete reviewed input configuration (including the other
    # routes and account-wide ceilings) through the signed manifest ID.
    config_digest = digest(canonical_json(config).encode())
    manifest_id = config["manifest_id"] + ":" + config_digest.removeprefix("sha256:")
    raw = provider_manifest_bytes(
        plan, approval_key_digest=verifier.key_digest, count_binding=binding,
        manifest_id=manifest_id, code_commit=config["code_commit"],
        account_identity=config["account_identity"],
        credential_identity=digest(config["credential_name"].encode()),
        expires_at_epoch=config["expires_at_epoch"], max_open=96)
    context = ApprovalContext("R0", manifest_id, raw, config["code_commit"],
                              config["grant_id"], config["actor_id"], config["account_identity"],
                              digest(config["credential_name"].encode()), config["not_before_epoch"],
                              config["expires_at_epoch"])
    opts = dict(manifest_raw=raw, call_bytes=sources["models"][k]["calls"], prompt_bytes=sources["models"][k]["prompts"],
                settings_bytes=sources["settings"], model_key=k, provider_name=routes[k]["provider_name"],
                expected_precision=routes[k]["precision"], accepted_model_names=plan.accepted_model_names,
                count_file=sources["counts"], count_digest=config["source_hashes"]["counts"],
                count_plans=plans, count_policies=policies)
    return Prepared(context, approval_message(context, operator_public_key=public_key), tokens, cost, opts)


def verify_prepared(prepared, public_key, *, manifest, message, signature, now_epoch):
    _require(manifest == prepared.context.manifest_raw and message == prepared.message,
             "R0_SETUP_REVIEW_BYTES")
    expected = json.loads(message)["operatorKeyDigest"]
    verifier = ApprovalVerifier(trusted_public_key=public_key, expected_key_digest=expected)
    return verifier.verify(prepared.context, signature_b64=base64.b64encode(signature).decode("ascii"),
                           now_epoch=now_epoch)


def _check_rotation(store,prepared):
    c=prepared.context
    manifest=c.manifest_raw
    _verified_snapshots(store)
    state=store.require_state(STREAM)
    _require(set(state["accounts"])=={c.account_identity}, "R0_SETUP_ACCOUNT_IDENTITY")
    account=state["accounts"][c.account_identity]
    _require(account.get("providerBound") is True and account["tokenLimit"]==prepared.account_tokens
             and account["costLimit"]==prepared.account_cost and not _account_fenced(state,c.account_identity),
             "R0_SETUP_ACCOUNT_LIMIT")
    model=json.loads(manifest)["model"]
    _require(c.grant_id not in state["phases"] and all(
        phase["paused"] and phase["accountId"]==c.account_identity
        and project(phase["manifestRaw"])[0]["model"]!=model
        and all(a["state"] not in {"reserved","started","record_wait"} for a in phase["attempts"].values())
        for phase in state["phases"].values()), "R0_SETUP_PRIOR_PHASE_NOT_CLOSED")
    held=account_liability(state,c.account_identity)
    plan=prepared.options["count_plans"][prepared.options["model_key"]]
    _require(held.tokens+plan.token_ceiling<=account["tokenLimit"]
             and held.cost_units+plan.cost_ceiling_units<=account["costLimit"],
             "R0_SETUP_ACCOUNT_REMAINING")


def attach_initial_phase(store, prepared, public_key, *, manifest, message, signature,
                         credential_root, credential_name, clock, first=True):
    """Attach a signed phase using governed service APIs, never raw ledger writes.

    A partial bootstrap is not restartable here; preserve it for audit. The
    operator must not create another ledger for the same account to evade
    liabilities. Subsequent phases use the separately signed rotation lane.
    """
    c = prepared.context
    verify_prepared(prepared, public_key, manifest=manifest, message=message,
                    signature=signature, now_epoch=clock())
    if first:
        _require(store.head_sequence() == 0, "R0_SETUP_EXISTING_LEDGER")
    else:
        _check_rotation(store,prepared)
    _require(digest(credential_name.encode()) == c.credential_identity,
             "R0_SETUP_CREDENTIAL_IDENTITY")
    sig = base64.b64encode(signature).decode("ascii")
    verifier = ApprovalVerifier(trusted_public_key=public_key,
                                expected_key_digest=json.loads(message)["operatorKeyDigest"])
    svc = RuntimeService(store, provider_approval_verifier=verifier,
        provider_running_commit=c.code_commit, provider_clock=clock,
        provider_credential_root=credential_root,
        provider_credential_bindings={c.account_identity: credential_name})
    # Precheck the registered credential before ledger mutation.
    svc.provider_probe_runtime()._credential(json.loads(manifest))
    namespace = "r0-" + digest(message).removeprefix("sha256:")[:32]
    mission, task, req, policy_id, use = (namespace+"-"+x for x in ("mission","task","approval","policy","use"))
    subject = {"actorId":c.subject_actor_id,"kind":"execution_plane"}
    gov = {"actorId":"r0-governance","kind":"governance_kernel"}
    bindings = [provider_commitment(manifest,c.manifest_id), provider_proof_commitment(sig,c.grant_id)]
    policy_digest = digest(b"manhattan-r0-signed-bootstrap-v1")
    objective = "Execute only the exactly signed Manhattan R0 model phase."
    def metadata(kind, actor, label, stamp, fp=None):
        cmd = namespace+"-"+label
        return commands.command(cmd,cmd,fp or digest(cmd.encode()),namespace,actor,kind,stamp)
    stamp = utc_timestamp(clock())
    intent = {"schemaVersion":"1.0.0","missionId":mission,"taskId":task,"requestId":req,
        "objective":objective,"rawRequest":objective,"normalizedRequest":objective,
        "scope":SCOPE,"constraints":[],"successCriteria":[{"criterionId":"r0-records",
            "statement":"Authoritative receipts for the approved call list.","requiresVerification":True}],
        "terminationCriteria":[],"unresolvedAmbiguities":[],"requiresApproval":True,
        "requestedCapability":PROVIDER_CAPABILITY,"operations":[OPERATION],"consequential":True,
        "capabilitySubject":subject,"capabilityConditions":CONDITIONS,"capabilityMaxUses":99,
        "maxAttempts":1,"resource":"https://openrouter.ai","operation":"R0 route qualification",
        "riskClassification":"consequential","policyReason":"Exact detached operator proof required.",
        "expiresAt":utc_timestamp(c.expires_at_epoch),"remainingUses":1,"correlationId":namespace,
        "externalCommitments":bindings}
    svc.create_mission_with_approval(intent,metadata("human","captain","mission",stamp))
    stamp = utc_timestamp(clock())
    svc.submit_human_approval_decision({"schemaVersion":"1.0.0","requestId":req,"decision":"approve",
        "operatorId":"captain","decidedAt":stamp,"note":"Verified detached operator signature.",
        "idempotencyKey":namespace+"-decision","correlationId":namespace,"sessionId":namespace},
        metadata("human","captain","decision",stamp),now=stamp)
    stamp = utc_timestamp(clock())
    policy = {"schemaVersion":"1.0.0","policyDecisionId":policy_id,"policyBundleDigest":policy_digest,
        "effect":"allow_with_conditions","subject":subject,"missionId":mission,"taskId":task,
        "requestedOperations":[OPERATION],"requestedScope":SCOPE,"conditions":CONDITIONS,
        "rationale":"Exact verified R0 scope only.","decidedBy":gov,"decidedAt":stamp,
        "externalCommitments":bindings}
    svc.evaluate_policy(policy,metadata(gov["kind"],gov["actorId"],"policy",stamp))
    # Issuance must start and end within one clock second. A refusal for that
    # reason commits nothing, so only it is repeated, with a new true timestamp.
    for attempt in range(5):
        stamp = utc_timestamp(clock())
        grant = {"schemaVersion":"1.0.0","grantId":c.grant_id,"subject":subject,"capabilityId":PROVIDER_CAPABILITY,
            "operations":[OPERATION],"scope":SCOPE,"policyDecisionId":policy_id,"policyBundleDigest":policy_digest,
            "approvalRequestId":req,"conditions":CONDITIONS,"maxUses":99,"validFrom":utc_timestamp(c.not_before_epoch),
            "validUntil":utc_timestamp(c.expires_at_epoch),"issuedBy":gov,"issuedAt":stamp,"externalCommitments":bindings}
        fp = commands.fingerprint("issue_grant_from_human_approval",{"requestId":req,"grant":grant,"useId":use})
        try:
            svc.issue_provider_probe_grant(req,grant,metadata(gov["kind"],gov["actorId"],"grant",stamp,fp),
                                          use_id=use,signature_b64=sig,**prepared.options)
            break
        except ManifestDenied as exc:
            if attempt == 4 or str(exc) not in {"R0_PROVIDER_ISSUE_TIME","R0_PROVIDER_ISSUE_CLOCK_CHANGED"}:
                raise
    rt = svc.provider_probe_runtime()
    actor = (gov["kind"],gov["actorId"])
    if first:
        rt.open_account(account_id=c.account_identity,token_limit=prepared.account_tokens,
                        cost_limit=prepared.account_cost,actor=actor,command_id=namespace+"-account")
    rt.attach(grant_id=c.grant_id,actor_id=c.subject_actor_id,actor=actor,
              command_id=namespace+"-attach",signature_b64=sig,**prepared.options)
    _verified_snapshots(store)
    return {"status":"attached_not_dispatched","grantId":c.grant_id,"ledgerSequence":store.head_sequence()}


def initialize(prepared, pub, *, manifest, message, signature, config, state_dir, driver_uid, socket_gid, socket_path):
    """Publish a service config last; a failed bootstrap never starts service."""
    root = _private_path(state_dir, directory=True)
    require_distinct_identity(driver_uid)
    _require(type(socket_gid) is int and socket_gid > 0, "R0_SETUP_SOCKET_GID")
    _require(socket_path.is_absolute() and socket_path.parent.resolve(strict=True)==socket_path.parent
             and not socket_path.exists() and not socket_path.is_symlink(), "R0_SETUP_SOCKET_PATH")
    _require({x.name for x in root.iterdir()} == {"credentials"}, "R0_SETUP_STATE_NOT_FRESH")
    creds = _private_path(root/"credentials", directory=True)
    verify_prepared(prepared,pub,manifest=manifest,message=message,signature=signature,now_epoch=int(time.time()))
    write_new(root/"service.lock",b"")
    write_new(root/"PROVIDER-MANHATTAN",MARKER)
    with exclusive_provider_state(root):
        register_service_credential(creds,account_id=config["account_identity"],credential_name=config["credential_name"])
        key=os.urandom(32)
        write_new(root/"ledger.key",key)
        with closing(EventStore(str(root/"ledger.sqlite3"),explicit_state_key=key)) as store:
            result=attach_initial_phase(store,prepared,pub,manifest=manifest,message=message,
                signature=signature,credential_root=creds,credential_name=config["credential_name"],
                clock=lambda:int(time.time()))
        write_new(root/"operator.pub",pub)
        for name, option in (("r0-calls.csv","call_bytes"),("r0-prompts.jsonl","prompt_bytes"),
                             ("r0-settings.json","settings_bytes")):
            write_new(root/name,prepared.options[option])
        service_config={"runningCommit":config["code_commit"],"operatorKeyDigest":config["operator_key_digest"],
            "credentialRoot":str(creds),"credentialName":config["credential_name"],"grantId":config["grant_id"],
            "actorId":config["actor_id"],"governanceActorId":"r0-governance","driverUid":driver_uid,
            "socketGid":socket_gid,"socketPath":str(socket_path),"modelKey":config["model_key"],
            "providerName":prepared.options["provider_name"],"precision":prepared.options["expected_precision"]}
        write_new(root/"r0-setup-config.json",canonical_json(config).encode())
        write_new(root/"provider-service.json",canonical_json(service_config).encode())
    return result


def rotate(prepared,pub,*,manifest,message,signature,config,state_dir):
    """One new signed model on the same ledger. No concurrent owner or reissue.

    Prior phase(s) must be durably paused and drained. A partial rotation is
    intentionally refused on retry; preserve the ledger and review manually.
    """
    verify_prepared(prepared,pub,manifest=manifest,message=message,signature=signature,now_epoch=int(time.time()))
    with exclusive_provider_state(state_dir) as root, closing(open_provider_store(root)) as store:
        old_host,supervisor=load_supervisor(root,store)
        prior_raw=_read_private(root,"r0-setup-config.json",65536)
        prior=json.loads(prior_raw,object_pairs_hook=_unique_object)
        old_phase=supervisor._phase()
        m,_=project(old_phase["manifestRaw"])
        _require(m["manifest_id"]==prior["manifest_id"]+":"+digest(prior_raw).removeprefix("sha256:"),
                 "R0_SETUP_PRIOR_CONFIG_PIN")
        changing={"manifest_id","grant_id","model_key","not_before_epoch","expires_at_epoch"}
        _require({k:v for k,v in prior.items() if k not in changing}==
                 {k:v for k,v in config.items() if k not in changing},
                 "R0_SETUP_STUDY_CONFIG_CHANGED")
        _require(_read_private(root,"operator.pub",32)==pub, "R0_SETUP_OPERATOR_CHANGED")
        # Archive the exact prior phase inputs, never credentials or ledger key.
        max_bytes={"r0-calls.csv":32*1024*1024,"r0-prompts.jsonl":32*1024*1024,
                   "r0-settings.json":1024*1024,"r0-setup-config.json":65536,"provider-service.json":65536}
        archive=root/("phase-"+digest(old_phase["manifestRaw"].encode()).removeprefix("sha256:"))
        # Prevalidate old phase and the account before creating archive files.
        _check_rotation(store,prepared)
        _require(not archive.exists(),"R0_SETUP_ROTATION_ALREADY_ATTEMPTED")
        archive.mkdir(mode=0o700)
        for name,maximum in max_bytes.items():
            write_new(archive/name,_read_private(root,name,maximum))
        result=attach_initial_phase(store,prepared,pub,manifest=manifest,message=message,signature=signature,
            credential_root=root/"credentials",credential_name=config["credential_name"],
            clock=lambda:int(time.time()),first=False)
        new_host=old_host|{"grantId":config["grant_id"],"modelKey":config["model_key"],
            "providerName":prepared.options["provider_name"],"precision":prepared.options["expected_precision"]}
        replacements={"r0-calls.csv":prepared.options["call_bytes"],"r0-prompts.jsonl":prepared.options["prompt_bytes"],
            "r0-settings.json":prepared.options["settings_bytes"],"r0-setup-config.json":canonical_json(config).encode(),
            "provider-service.json":canonical_json(new_host).encode()}
        # Stage all files with exclusive names. Install the selector last.
        for name,data in replacements.items():
            write_new(root/("next-"+name),data)
        for name in replacements:
            os.replace(root/("next-"+name),root/name)
            fd=os.open(root,os.O_RDONLY|os.O_DIRECTORY)
            try: os.fsync(fd)
            finally: os.close(fd)
        return result


def read_bounded(path, maximum):
    with Path(path).open("rb") as f:
        data = f.read(maximum + 1)
    _require(0 < len(data) <= maximum, "R0_SETUP_INPUT_SIZE")
    return data


def write_new(path, data):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=["prepare", "verify", "initialize", "rotate"])
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--sources", type=Path, required=True)
    parser.add_argument("--operator-public-key", type=Path, required=True)
    parser.add_argument("--review-dir", type=Path, required=True)
    parser.add_argument("--signature", type=Path)
    parser.add_argument("--state-dir",type=Path)
    parser.add_argument("--driver-uid",type=int)
    parser.add_argument("--socket-gid",type=int)
    parser.add_argument("--socket-path",type=Path)
    args = parser.parse_args()
    config = json.loads(read_bounded(args.config, 65536), object_pairs_hook=_unique_object)
    pub = read_bounded(args.operator_public_key, 32)
    verify_running_source(config["code_commit"])
    source = {"settings": read_bounded(args.sources / "r0-settings.json", 1024 * 1024),
              "counts": read_bounded(args.sources / "r0-counts.jsonl", 4 * 1024 * 1024),
              "models": {}}
    for model in config["routes"]:
        _require(type(model) is str and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", model) is not None,
                 "R0_SETUP_MODEL_DIRECTORY")
        source["models"][model] = {
            k: read_bounded(args.sources / model / name, 32 * 1024 * 1024)
            for k, name in FILES.items()}
    prepared = prepare(config, source, pub)
    if args.action == "prepare":
        _require(args.signature is None, "R0_SETUP_UNEXPECTED_SIGNATURE")
        args.review_dir.mkdir(mode=0o700, exist_ok=False)
        write_new(args.review_dir / "config.json", canonical_json(config).encode())
        write_new(args.review_dir / "manifest.json", prepared.context.manifest_raw)
        write_new(args.review_dir / "approval-message.json", prepared.message)
        print(json.dumps({"manifestDigest": digest(prepared.context.manifest_raw),
                          "approvalMessageDigest": digest(prepared.message),
                          "accountTokenLimit": prepared.account_tokens,
                          "accountCostLimitUnits": prepared.account_cost,
                          "status": "unsigned_no_authority"}, sort_keys=True))
    else:
        _require(args.signature is not None, "R0_SETUP_SIGNATURE_REQUIRED")
        _require(read_bounded(args.review_dir/"config.json",65536)==canonical_json(config).encode(),
                 "R0_SETUP_REVIEW_CONFIG")
        review = dict(manifest=read_bounded(args.review_dir/"manifest.json",32*1024*1024),
            message=read_bounded(args.review_dir/"approval-message.json",65536),
            signature=read_bounded(args.signature,64))
        if args.action=="verify":
            proof = verify_prepared(prepared,pub,**review,now_epoch=int(time.time()))
            print(json.dumps({"status":"signature_verified_no_grant",**proof},sort_keys=True))
        elif args.action=="initialize":
            _require(all(x is not None for x in (args.state_dir,args.driver_uid,args.socket_gid,args.socket_path)),
                     "R0_SETUP_HOST_CONFIG")
            print(json.dumps(initialize(prepared,pub,**review,config=config,state_dir=args.state_dir,
                driver_uid=args.driver_uid,socket_gid=args.socket_gid,socket_path=args.socket_path),sort_keys=True))
        else:
            _require(args.state_dir is not None and all(x is None for x in
                (args.driver_uid,args.socket_gid,args.socket_path)), "R0_SETUP_ROTATE_HOST_CONFIG")
            print(json.dumps(rotate(prepared,pub,**review,config=config,state_dir=args.state_dir),sort_keys=True))



if __name__ == "__main__":
    main()
