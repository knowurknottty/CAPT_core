"""Actual scratch approval/grant transfer; no provider request or installed host."""
import base64
from contextlib import closing
import os

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from capt_runtime.aggregates import CapabilityAggregate,HumanApprovalAggregate
from capt_runtime.errors import AuthorityViolation
from capt_runtime.manifest_execution_contract import ManifestDenied,digest
from capt_runtime.manifest_external_approval import ApprovalContext,ApprovalVerifier,approval_message
from capt_runtime.manifest_probe_authority import PROVIDER_CAPABILITY
from capt_runtime.manifest_provider_authority import provider_manifest_bytes,provider_commitment,provider_proof_commitment,OPERATION,SCOPE,CONDITIONS
from capt_runtime.manifest_route_probe import compile_probe_plan
from capt_runtime.replay import full_replay
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from test_human_approval_capability_binding import intent,policy,grant,meta,grant_meta
from test_manifest_probe_authority import COMMIT,ISSUED,EXPIRES
from test_manifest_route_probe import sources


def provision(store,signer_out=None,*,native=False):
    c,p,s=sources()
    plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
        expected_prompt_hash=digest(p),expected_settings_hash=digest(s),model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    key=Ed25519PrivateKey.generate()
    if signer_out is not None: signer_out.append(key)
    pub=key.public_key().public_bytes_raw()
    context=dict(manifest_id="provider-fixture",code_commit=COMMIT,credential_identity=digest(b"fake-key"),
                 account_identity="fixture-account",expires_at_epoch=EXPIRES,max_open=96)
    count_opts={}
    if native:
        from test_manifest_prompt_counts import fixture,raw as count_bytes
        from capt_runtime.manifest_prompt_counts import build_count_binding
        rows,plans,policies=fixture()
        count_file=count_bytes(rows)
        count_opts=dict(count_file=count_file,count_digest=digest(count_file),count_plans=plans,count_policies=policies)
        binding=build_count_binding(count_file,expected_digest=digest(count_file),plans=plans,policies=policies,model_key="FIX")
        context["count_binding"]=binding
    raw=provider_manifest_bytes(plan,approval_key_digest=digest(pub),**context)
    i,pd,g=intent(),policy(),grant()
    signed=ApprovalContext("R0",context["manifest_id"],raw,COMMIT,g["grantId"],"exec-cvw",
                context["account_identity"],context["credential_identity"],ISSUED,EXPIRES)
    sig=base64.b64encode(key.sign(approval_message(signed,operator_public_key=pub))).decode()
    bindings=[provider_commitment(raw,context["manifest_id"]),provider_proof_commitment(sig,g["grantId"])]
    i.update(requestedCapability=PROVIDER_CAPABILITY,scope=SCOPE,operations=[OPERATION],
             capabilityConditions=CONDITIONS,capabilityMaxUses=99,externalCommitments=bindings)
    pd.update(requestedScope=SCOPE,requestedOperations=[OPERATION],conditions=CONDITIONS,externalCommitments=bindings)
    g.update(capabilityId=PROVIDER_CAPABILITY,scope=SCOPE,operations=[OPERATION],conditions=CONDITIONS,maxUses=99,
             externalCommitments=bindings,validFrom=g["issuedAt"])
    verifier=ApprovalVerifier(trusted_public_key=pub,expected_key_digest=digest(pub))
    svc=RuntimeService(store,provider_approval_verifier=verifier,provider_running_commit=COMMIT,provider_clock=lambda:ISSUED)
    svc.create_mission_with_approval(i,meta("create-provider","human","captain"))
    svc.submit_human_approval_decision({"schemaVersion":"1.0.0","requestId":i["requestId"],"decision":"approve",
        "operatorId":"captain","decidedAt":"2026-09-28T03:00:05Z","note":"Synthetic only",
        "idempotencyKey":"provider-fixture-approval","correlationId":i["correlationId"],"sessionId":"fixture"},
        meta("decide-provider","human","captain"),now="2026-09-28T03:00:05Z")
    svc.evaluate_policy(pd,meta("policy-provider","governance_kernel","gov-1"))
    opts=dict(use_id="fixture-use",manifest_raw=raw,signature_b64=sig,call_bytes=c,prompt_bytes=p,settings_bytes=s,
              model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    opts.update(count_opts)
    return svc,i,g,opts


@pytest.fixture(autouse=True)
def scratch_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64",base64.b64encode(os.urandom(32)).decode())


def test_real_atomic_specialized_transfer_then_offline_denial():
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        metadata=grant_meta("provider-grant",g,"fixture-use")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_HOST_NOT_CONFIGURED"):
            RuntimeService(store).issue_provider_probe_grant(i["requestId"],g,metadata,**opts)
        with pytest.raises(AuthorityViolation):
            svc.issue_grant_from_human_approval(i["requestId"],g,metadata,use_id="fixture-use")
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_APPROVAL_BINDING"):
            svc.issue_provider_probe_grant(i["requestId"],g,metadata,**(opts|{"signature_b64":base64.b64encode(bytes(64)).decode()}))
        assert store.head_sequence()==head
        assert store.require_state(HumanApprovalAggregate.stream_id(i["requestId"]))["state"]=="approved"
        r=svc.issue_provider_probe_grant(i["requestId"],g,metadata,**opts)
        assert r["approvalState"]=="consumed" and r["grantState"]=="granted"
        assert svc.issue_provider_probe_grant(i["requestId"],g,metadata,**opts)["status"]=="idempotent"
        cap=store.require_state(CapabilityAggregate.stream_id(g["grantId"]))
        assert cap["capabilityId"]==PROVIDER_CAPABILITY and cap["lease"] is None
        assert cap["externalCommitments"][1]==provider_proof_commitment(opts["signature_b64"],g["grantId"])
        assert full_replay(store).aggregates[CapabilityAggregate.stream_id(g["grantId"])]==cap
        # Offline attach must reject provider manifest even with this actual valid grant.
        rt=svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED)
        with pytest.raises(ManifestDenied):
            rt.attach(grant_id=g["grantId"],manifest_raw=opts["manifest_raw"],actor_id="exec-cvw",
                actor=("governance_kernel","gov-1"),command_id="must-deny",
                **{k:opts[k] for k in ("call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")})


def test_provider_attach_reserve_replay_and_no_fixture_callback(tmp_path):
    from capt_runtime.aggregates.offline_probe import STREAM,project
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        _scratch_credential(svc,tmp_path/"private")
        rt=svc.provider_probe_runtime()
        gov=("governance_kernel","gov-1"); actor=("execution_plane","exec-cvw")
        m,plan=project(opts["manifest_raw"].decode())
        rt.open_account(account_id=m["account_identity"],token_limit=10**9,cost_limit=10**15,actor=gov,command_id="provider-account")
        inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
        with pytest.raises(ManifestDenied):
            rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="bad-attach",
                      **(inputs|{"signature_b64":base64.b64encode(bytes(64)).decode()}))
        rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="provider-attach",**inputs)
        call_id=next(iter(plan.calls))
        rt.reserve(g["grantId"],call_id,actor=actor,command_id="provider-reserve")
        state=store.require_state(STREAM)
        assert state["phases"][g["grantId"]]["attempts"][call_id]["state"]=="reserved"
        assert full_replay(store).aggregates[STREAM]==state
        head=store.head_sequence()
        callbacks=[]
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_TRANSPORT_NOT_ENABLED"):
            rt.execute(g["grantId"],call_id,body=b"wrong",provider=lambda *a,**k:callbacks.append(1),
                       actor=actor,command_id="callback")
        assert not callbacks and store.head_sequence()==head
        # An otherwise configured process with the wrong pinned operator key
        # must not attach or reserve even though ledger replay is valid.
        evil=Ed25519PrivateKey.generate().public_key().public_bytes_raw()
        wrong=RuntimeService(store,provider_approval_verifier=ApprovalVerifier(trusted_public_key=evil,expected_key_digest=digest(evil)),
            provider_running_commit=COMMIT,provider_clock=lambda:ISSUED).provider_probe_runtime()
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_APPROVAL_KEY"):
            wrong.reserve(g["grantId"],call_id,actor=actor,command_id="forged-host")
        assert store.head_sequence()==head


def test_provider_cannot_attach_offline_budget(tmp_path):
    from capt_runtime.aggregates.offline_probe import STREAM
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        gov=("governance_kernel","gov-1")
        _scratch_credential(svc,tmp_path/"private")
        svc.offline_probe_runtime(running_commit=COMMIT,clock=lambda:ISSUED).open_account(
            account_id="fixture-account",token_limit=10**9,cost_limit=10**15,actor=gov,command_id="offline-account")
        head=store.head_sequence()
        inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
        with pytest.raises(ManifestDenied,match="R0_ACCOUNT_MODE"):
            svc.provider_probe_runtime().attach(grant_id=g["grantId"],actor_id="exec-cvw",actor=gov,command_id="bad-budget",**inputs)
        assert store.head_sequence()==head and not store.require_state(STREAM)["phases"]


def _scratch_credential(svc,root):
    from capt_runtime.manifest_provider_transport import register_service_credential
    secret=b"synthetic-test-only-"+os.urandom(32).hex().encode()
    root.mkdir(mode=0o700)
    path=root/"provider-fixture-account.key"
    path.write_bytes(secret); path.chmod(0o600)
    assert register_service_credential(root.resolve(),account_id="fixture-account",credential_name="fake-key")==digest(b"fake-key")
    svc._provider_credential_root=root.resolve()
    svc._provider_credential_bindings={"fixture-account":"fake-key"}
    return secret


def _reserved_provider(store, root, *, reserve_first=True,signer_out=None,native=False):
    from capt_runtime.aggregates.offline_probe import project
    svc,i,g,opts=provision(store,signer_out,native=native)
    svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
    secret=_scratch_credential(svc,root)
    rt=svc.provider_probe_runtime()
    gov=("governance_kernel","gov-1"); actor=("execution_plane","exec-cvw")
    m,_=project(opts["manifest_raw"].decode())
    rt.open_account(account_id=m["account_identity"],token_limit=10**9,cost_limit=10**15,actor=gov,command_id="provider-account")
    inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
    inputs.update({k:opts[k] for k in ("count_file","count_digest","count_plans","count_policies") if k in opts})
    rt.attach(grant_id=g["grantId"],actor_id=actor[1],actor=gov,command_id="provider-attach",**inputs)
    c,p,s=(opts[k] for k in ("call_bytes","prompt_bytes","settings_bytes"))
    plan=compile_probe_plan(call_bytes=c,prompt_bytes=p,settings_bytes=s,expected_call_hash=digest(c),
        expected_prompt_hash=digest(p),expected_settings_hash=digest(s),model_key="FIX",provider_name="Fixture",expected_precision="fp8")
    call_id=next(iter(plan.calls))
    if reserve_first:
        rt.reserve(g["grantId"],call_id,actor=actor,command_id="provider-reserve")
    return rt,g["grantId"],call_id,plan,secret,actor,gov


def test_provider_preflight_denials_without_dns(tmp_path,monkeypatch):
    from capt_runtime import manifest_provider_runtime as pr
    from capt_runtime.aggregates.offline_probe import STREAM
    with closing(EventStore(":memory:")) as store:
        rt,g,c,plan,secret,actor,gov=_reserved_provider(store,tmp_path/"private")
        body=plan.calls[c].request_bytes
        monkeypatch.setattr(pr,"resolve_fixed_host",lambda **kw: pytest.fail("DNS must not be reached"))
        head=store.head_sequence()
        for wrong_body,who,reason in [(b"wrong",actor,"R0_REQUEST_DIGEST"),(body,gov,"R0_DISPATCH_FENCED")]:
            with pytest.raises(ManifestDenied,match=reason):
                rt.execute_provider_request(g,c,body=wrong_body,actor=who,command_id="deny")
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_TRANSPORT_OWNER"):
            rt.start(g,c,body=body,actor=actor,command_id="direct-start",stream_mode="provider_https_v1")
        (rt._credential_root/"provider-fixture-account.key").write_bytes(b"synthetic-rotated-"+os.urandom(32).hex().encode())
        with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
            rt.execute_provider_request(g,c,body=body,actor=actor,command_id="bad-secret")
        assert store.head_sequence()==head
        assert store.require_state(STREAM)["phases"][g]["attempts"][c]["state"]=="reserved"


@pytest.mark.parametrize("variant",["valid","success-record","success-record-sweep","success-record-unavailable","success-record-mismatch","success-record-wrong-id","pause","rotate-before-send","lookup","lookup-expired","lookup-wrong-key","lookup-late","lookup-tcp","lookup-sweep","lookup-auto","reopen","reopen-credit","connect-retry","connect-fail","dns-retry","retry-pause","native-pass","native-expired","native-partial","native-cutoff","native-sweep","native-error-expired"])
def test_provider_real_tls_stream_over_substituted_socket_boundary(tmp_path,monkeypatch,variant):
    """Actual credential, request writer, TLS, SSE and ledger; no TCP qualification.

    The test alone replaces connection establishment with authenticated AF_UNIX
    TLS and uses the corresponding bounded response constructor. All other
    service dispatch and durable proof paths are the production code.
    """
    import socket,threading,ssl,json
    from types import SimpleNamespace
    from capt_runtime import manifest_provider_runtime as pr,manifest_provider_transport as pt
    from capt_runtime.aggregates.offline_probe import STREAM
    from capt_runtime.offline_probe_http import OfflineHTTPResponse
    from test_manifest_https_fixture import contexts
    from test_manifest_probe_stream import stream
    with closing(EventStore(":memory:")) as store:
        signers=[]
        rt,g,c,plan,secret,actor,gov=_reserved_provider(store,tmp_path/"private",signer_out=signers,native=variant.startswith("native-"))
        body=plan.calls[c].request_bytes
        client,server,der=contexts(tmp_path,hostname="openrouter.ai")
        server.num_tickets=0
        lookup_mode=variant.startswith("lookup") or variant=="native-error-expired"
        pause=variant in {"pause","rotate-before-send"}
        next_cert=tmp_path/"next-cert"; next_cert.mkdir()
        cc2,sc2,der2=contexts(next_cert,hostname="openrouter.ai")
        sc2.num_tickets=0
        assert der!=der2
        received=[]; errors=[]; threads=[]
        raw_sse=stream(SimpleNamespace(plan=plan))
        response=b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nX-Generation-Id: gen-fixture-001\r\n"+f"Content-Length: {len(raw_sse)}\r\n\r\n".encode()+raw_sse
        if lookup_mode:
            error=b'{"error":{"code":502,"message":"synthetic"}}'
            response=b"HTTP/1.1 502 Bad Gateway\r\nX-Generation-Id: gen-fixture-001\r\n"+f"Content-Length: {len(error)}\r\n\r\n".encode()+error
        elif variant.startswith("reopen"):
            # A malformed key/balance refusal fences but does not prove zero.
            code=b"402 Payment Required" if variant=="reopen-credit" else b"401 Unauthorized"
            response=b"HTTP/1.1 "+code+b"\r\nX-Generation-Id: gen-fixture-001\r\nContent-Length: 1\r\n\r\nx"
        record=json.dumps({"data":{"id":"gen-fixture-001","native_tokens_prompt":5,
            "native_tokens_completion":0,"native_tokens_reasoning":0,"total_cost":0}}).encode()
        if variant.startswith("success-record"):
            record=json.dumps({"data":{"id":"wrong-id" if variant.endswith("wrong-id") else "gen-fixture-001",
                "native_tokens_prompt":71,"native_tokens_completion":29,"native_tokens_reasoning":3,
                "tokens_prompt":700 if variant.endswith("mismatch") else 70,"tokens_completion":30,
                "total_cost":0.00000001001}}).encode()
        if variant.startswith("native-") and not lookup_mode:
            record=json.dumps({"data":{"id":"gen-fixture-001","model":plan.model,"provider_name":"Fixture",
                       "native_tokens_prompt":71,"native_tokens_completion":29 if variant!="native-partial" else None,
                       "native_tokens_reasoning":3,"tokens_prompt":700,"tokens_completion":900,
                       "total_cost":0.00000001001}}).encode()
        record_response=b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"+f"Content-Length: {len(record)}\r\n\r\n".encode()+record
        def peer_worker(sx,right,is_lookup):
            def peer():
                first=None
                try:
                    if type(right) is tuple:
                        listener=right[0]
                        try: raw,_=listener.accept()
                        finally: listener.close()
                    else:
                        raw=right
                    with sx.wrap_socket(raw,server_side=True) as sock,sock.makefile("rb") as rd:
                        sock.settimeout(5)
                        first=rd.readline()
                        if not first:return
                        assert first==(b"GET /api/v1/generation?id=gen-fixture-001 HTTP/1.1\r\n" if is_lookup else b"POST /api/v1/chat/completions HTTP/1.1\r\n")
                        headers={}
                        while True:
                            line=rd.readline()
                            if line==b"\r\n":break
                            assert line
                            k,v=line.split(b":",1); assert k not in headers; headers[k]=v.strip()
                        assert headers[b"Authorization"]==b"Bearer "+secret
                        assert headers[b"Host"]==b"openrouter.ai"
                        received.append(rd.read(int(headers.get(b"Content-Length",b"0"))))
                        assert (b"Content-Length" not in headers)==is_lookup
                        if variant in {"native-expired","native-error-expired"} and not is_lookup:
                            rt.clock=lambda:EXPIRES-1
                        outgoing=record_response if is_lookup else response
                        if variant=="native-partial" and is_lookup and len(received)==3:
                            complete=json.loads(record)
                            complete["data"]["native_tokens_completion"]=29
                            complete=json.dumps(complete).encode()
                            outgoing=b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"+f"Content-Length: {len(complete)}\r\n\r\n".encode()+complete
                        sock.sendall(outgoing)
                except (BrokenPipeError,ConnectionResetError) as exc:
                    if not pause or first is not None: errors.append(exc)
                except BaseException as exc:
                    errors.append(exc)
            thread=threading.Thread(target=peer,daemon=True); thread.start(); threads.append(thread)
        connect_count=[]; dns_count=[]
        def connect(req,resolution,*,deadline):
            connect_count.append(1)
            if variant=="success-record-unavailable" and threads:
                raise ConnectionResetError("synthetic lookup preconnect failure")
            if variant=="connect-fail" or (variant in {"connect-retry","retry-pause"} and len(connect_count)==1):
                if variant=="retry-pause": rt.pause(g,actor=gov,command_id="pause-during-retry")
                raise ConnectionResetError("synthetic before TLS")
            is_lookup=bool(threads)
            cx,sx=(cc2,sc2) if is_lookup else (client,server)
            left,right=socket.socketpair()
            peer_worker(sx,right,is_lookup)
            left.settimeout(5)
            sock=cx.wrap_socket(left,server_hostname="openrouter.ai")
            req._sock=sock
            assert sock.context.check_hostname and sock.context.verify_mode==ssl.CERT_REQUIRED
            req._peer={"tlsHost":sock.server_hostname,"tlsVersion":sock.version(),"tlsPeerDigest":digest(sock.getpeercert(binary_form=True))}
            req._connect_attempted=True
        if variant=="lookup-tcp":
            # Real TCP/TLS transport end to end with only address/trust
            # policy substituted by the test. No provider route is used.
            addresses=[]
            def resolve(**kw):
                listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
                try: listener.bind(("127.0.0.1",0))
                except PermissionError:
                    listener.close()
                    pytest.skip("host denies local TCP bind; joined path requires qualified isolated host")
                listener.listen(1); listener.settimeout(5)
                is_lookup=bool(threads)
                addr=listener.getsockname(); addresses.append(addr)
                peer_worker(sc2 if is_lookup else server,(listener,),is_lookup)
                return socket.AF_INET,addr
            monkeypatch.setattr(pr,"resolve_fixed_host",resolve)
            monkeypatch.setattr(pt,"_public_address",lambda f,a:f==socket.AF_INET and a in addresses)
            monkeypatch.setattr(pt,"_tls_context",lambda:cc2 if len(threads)==2 else client)
        else:
            def resolve(**kw):
                dns_count.append(1)
                if variant=="dns-retry" and len(dns_count)==1: raise ManifestDenied("PROVIDER_DNS_FAILURE")
                return socket.AF_INET,("1.1.1.1",443)
            monkeypatch.setattr(pr,"resolve_fixed_host",resolve)
            monkeypatch.setattr(pt.DirectHTTPSRequest,"connect",connect)
            monkeypatch.setattr(pt,"_ProviderHTTPResponse",OfflineHTTPResponse)
        if pause:
            start=rt.start
            def paused_start(*a,**kw):
                result=start(*a,**kw)
                if variant=="pause":
                    rt.pause(g,actor=gov,command_id="pause-before-send")
                else:
                    (rt._credential_root/"provider-fixture-account.key").write_bytes(b"synthetic-rotated-"+os.urandom(32).hex().encode())
                return result
            monkeypatch.setattr(rt,"start",paused_start)
        if variant in {"connect-fail","retry-pause"}:
            with pytest.raises((ConnectionResetError,ManifestDenied)):
                rt.execute_provider_request(g,c,body=body,actor=actor,command_id="provider-http")
            state=store.require_state(STREAM); phase=state["phases"][g]
            assert not threads and not received and phase["paused"]
            assert len(connect_count)==(3 if variant=="connect-fail" else 1)
            assert phase["attempts"][c]["receipt"]["ending"]=="reissue_exhausted"
            assert phase["attempts"][c]["startedEpoch"] is None
            assert full_replay(store).aggregates[STREAM]==state
            return
        try:
            receipt=rt.execute_provider_request(g,c,body=body,actor=actor,command_id="provider-http")
        finally:
            for thread in threads: thread.join(6)
        assert len(threads)==1 and not threads[0].is_alive() and not errors
        state=store.require_state(STREAM)
        a=state["phases"][g]["attempts"][c]
        if lookup_mode:
            assert received==[body] and receipt["status"]=="record_wait" and a["state"]=="record_wait"
            head=store.head_sequence()
            with pytest.raises(ManifestDenied,match="HTTP_LOOKUP_AUTHORITY"):
                rt.execute_provider_lookup(g,c,actor=actor,command_id="not-governance")
            with pytest.raises(ManifestDenied,match="HTTP_LOOKUP_OWNER"):
                rt._http_event(g,c,"lookup_start",actor=gov,command_id="fake")
            with pytest.raises(ManifestDenied):
                rt.observe_http_record_fixture(g,c,status=200,raw=record,actor=gov,command_id="fake-record")
            assert store.head_sequence()==head and len(threads)==1
            if variant=="lookup-expired":
                rt.clock=lambda:EXPIRES
                with pytest.raises(ManifestDenied):
                    rt.execute_provider_lookup(g,c,actor=gov,command_id="expired")
                assert store.head_sequence()==head and len(threads)==1
            elif variant=="lookup-wrong-key":
                (rt._credential_root/"provider-fixture-account.key").write_bytes(b"synthetic-rotated-"+os.urandom(32).hex().encode())
                with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
                    rt.execute_provider_lookup(g,c,actor=gov,command_id="wrong-key")
                assert store.head_sequence()==head and len(threads)==1
            else:
                if variant=="lookup-late":
                    rt.clock=lambda:ISSUED+600
                if variant=="native-error-expired":
                    rt.clock=lambda:EXPIRES
                if variant in {"lookup-sweep","lookup-auto"}:
                    from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor
                    supervisor=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],
                        governance_actor_id=gov[1],compiled_plan=plan)
                    supervisor.start(start_sweeper=variant=="lookup-auto")
                    try:
                        if variant=="lookup-sweep":
                            assert supervisor.sweep_once()==((c,"observed"),)
                        else:
                            import time
                            deadline=time.monotonic()+10
                            while store.require_state(STREAM)["phases"][g]["attempts"][c]["state"]=="record_wait":
                                assert time.monotonic()<deadline and not supervisor._worker_fault
                                time.sleep(.02)
                        result=store.require_state(STREAM)["phases"][g]["attempts"][c]["http"]["lookupAttempts"][-1]
                    finally:
                        assert supervisor.stop()
                else:
                    result=rt.execute_provider_lookup(g,c,actor=gov,command_id="lookup")
                for thread in threads: thread.join(6)
                assert len(threads)==2 and all(not t.is_alive() for t in threads) and not errors
                assert received==[body,b""] and result["outcome"]=="record"
                assert result["peerDigest"]==digest(der2) and result["peerDigest"]!=digest(der)
                assert result["publicHeaderDigest"]==digest(pt.provider_lookup_header("gen-fixture-001"))
                state=store.require_state(STREAM)
                a=state["phases"][g]["attempts"][c]
                assert a["receipt"]["ending"]==("indeterminate" if variant=="lookup-late" else "reissue_exhausted")
                head=store.head_sequence()
                with pytest.raises(ManifestDenied,match="J13_LOOKUP_STATE" if variant=="native-error-expired" else "HTTP_LOOKUP_CADENCE"):
                    rt.execute_provider_lookup(g,c,actor=gov,command_id="duplicate")
                assert store.head_sequence()==head and len(threads)==2
        elif variant.startswith("native-"):
            from capt_runtime.aggregates.offline_probe import phase_liability
            assert receipt["ending"]=="valid" and not receipt["probePassed"]
            assert a["http"]["nativeRecordWait"]["outcome"]=="pending"
            assert phase_liability(state["phases"][g]).tokens==plan.calls[c].token_limit
            with pytest.raises(ManifestDenied):
                rt.reserve(g,"fixture-2",actor=actor,command_id="gate-blocked")
            if variant=="native-cutoff":
                rt.clock=lambda:ISSUED+600
                assert rt.reconcile_http_waits(actor=gov,command_id="expiry")==((g,c),)
                with pytest.raises(ManifestDenied):
                    rt.execute_provider_lookup(g,c,actor=gov,command_id="too-late")
                assert len(threads)==1
            else:
                if variant=="native-expired":
                    rt.clock=lambda:EXPIRES
                if variant in {"native-sweep","native-expired"}:
                    from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor
                    sup=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],governance_actor_id=gov[1],compiled_plan=plan)
                    sup.start(start_sweeper=False)
                    assert sup.dispatch({"op":"receipt","grantId":g,"callId":c})["status"]=="pending"
                    if variant=="native-expired":
                        from capt_runtime.manifest_provider_service import reconcile_expired
                        reconcile_expired(sup,threading.Event())
                    else:
                        assert sup.sweep_once()==((c,"observed"),)
                    assert sup.dispatch({"op":"receipt","grantId":g,"callId":c})["status"]=="recorded"
                    assert sup.sweep_once()==()
                    assert sup.stop()
                else:
                    result=rt.execute_provider_lookup(g,c,actor=gov,command_id="native-record")
                for thread in threads:thread.join(6)
                assert not errors and received==[body,b""]
                after=store.require_state(STREAM)["phases"][g]["attempts"][c]
                assert after["http"]["nativeRecordWait"]["outcome"]==("pending" if variant=="native-partial" else "passed")
                assert after["receipt"]["probePassed"]==(variant!="native-partial")
                if variant in {"native-pass","native-sweep"}:
                    rt.reserve(g,"fixture-2",actor=actor,command_id="gate-open")
                else:
                    with pytest.raises(ManifestDenied):
                        rt.reserve(g,"fixture-2",actor=actor,command_id="still-denied")
                if variant=="native-partial":
                    with pytest.raises(ManifestDenied):
                        rt.execute_provider_lookup(g,c,actor=gov,command_id="too-fast")
                    rt.clock=lambda:ISSUED+5
                    rt.execute_provider_lookup(g,c,actor=gov,command_id="complete-record")
                    for thread in threads:thread.join(6)
                    assert not errors and received==[body,b"",b""]
                    assert store.require_state(STREAM)["phases"][g]["attempts"][c]["receipt"]["probePassed"]
                    rt.reserve(g,"fixture-2",actor=actor,command_id="gate-after-retry")
            assert full_replay(store).aggregates[STREAM]==store.require_state(STREAM)
            # Real ledger verification and scratch TLS observations; no
            # provider timing/precision claim and no additional event.
            from capt_runtime.manifest_route_evidence import route_observation_report
            before=store.head_sequence()
            report=route_observation_report(store,g)
            assert report["ledgerSequence"]==before==store.head_sequence()
            assert report["ledgerChainDigest"]==store.head_chain()
            assert len(report["rows"])==99 and report["routeQualification"]=="not_evaluated"
            assert report["highestDurablyObservedOutstandingBurstRequests"]==0
            assert report["physicalProviderConcurrency"] is None
            assert report["precisionActuallyServed"] is None
            assert report["slowestApproxEndToEndCompletionTokensPerSecond"] is None
            assert report["slowestRoundingConservativeEndToEndCompletionTokensPerSecond"] is None
            row=report["rows"][0]
            assert row["invocationId"]==c and row["ending"]=="valid"
            assert row["observations"]["durableStart"]["sequence"]<row["observations"]["requestObserved"]["sequence"]
            assert row["observations"]["requestObserved"]["sequence"]<row["observations"]["responseHeadObserved"]["sequence"]
            assert row["observations"]["responseHeadObserved"]["sequence"]<=row["observations"]["firstContentOrReasoningObserved"]["sequence"]
            assert row["observations"]["firstContentOrReasoningObserved"]["sequence"]<=row["observations"]["streamTerminalOrClosedObserved"]["sequence"]
            assert row["streamPromptTokens"]==70 and row["streamCompletionTokens"]==30
            assert row["elapsedClock"]=="network" and row["observedElapsedSeconds"]*1000==row["observations"]["networkElapsedMilliseconds"]
            if row["recordOutcome"]=="passed":
                assert row["roundingConservativeEndToEndCompletionTokensPerSecond"]==30/(row["observedElapsedSeconds"]+1)
            assert row["recordOutcome"]==("missing" if variant=="native-cutoff" else "passed")
            assert row["nativeCompletionTokens"]==(None if variant=="native-cutoff" else 29)
            assert report["streamRecordMismatchCallCount"]==(0 if variant=="native-cutoff" else 1)
            assert report["streamRecordMismatchFieldCount"]>=report["streamRecordMismatchCallCount"]
            assert not report["allNativeRecordChecksPassed"]
            assert report["rows"][3]["observations"]=={}
            return
        elif variant.startswith("success-record"):
            before=receipt.copy()
            assert receipt["ending"]=="valid"
            with pytest.raises(ManifestDenied,match="HTTP_LOOKUP_AUTHORITY"):
                rt.execute_provider_lookup(g,c,actor=actor,command_id="not-governance")
            if variant=="success-record-unavailable":
                from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor
                sup=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],governance_actor_id=gov[1],
                                            compiled_plan=plan,collect_success_records=True)
                sup.start(start_sweeper=False)
                try:
                    h0=store.head_sequence()
                    for _ in range(3):
                        sup._last_lookup_attempt[c]=-float("inf")  # synthetic cadence witness
                        assert sup.sweep_once()==((c,"unavailable"),)
                    sup._last_lookup_attempt[c]=-float("inf")
                    assert sup.sweep_once()==()
                    assert len(connect_count)==4 and len(threads)==1 and store.head_sequence()==h0
                    assert full_replay(store).aggregates[STREAM]==store.require_state(STREAM)
                finally:assert sup.stop()
                return
            if variant=="success-record-sweep":
                from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor
                sup=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],governance_actor_id=gov[1],
                                             compiled_plan=plan,collect_success_records=True)
                sup.start(start_sweeper=False)
                try:
                    assert sup.sweep_once()==((c,"observed"),)
                    assert sup.sweep_once()==()
                    result=store.require_state(STREAM)["phases"][g]["attempts"][c]["http"]["lookupAttempts"][-1]
                finally:assert sup.stop()
            else:
                result=rt.execute_provider_lookup(g,c,actor=gov,command_id="success-record")
            for thread in threads: thread.join(6)
            assert not errors and received==[body,b""]
            state=store.require_state(STREAM)
            phase=state["phases"][g]
            assert phase["attempts"][c]["receipt"]==before
            if variant.endswith("wrong-id"):
                assert result["outcome"]=="unqualified"
            else:
                assert result["outcome"]=="success_record"
                evidence=result["evidence"]
                assert evidence["nativePrompt"]==71 and evidence["nativeReasoning"]==3
                assert evidence["comparisons"]=={"prompt":"mismatch" if variant.endswith("mismatch") else "match",
                                                "completion":"match","cost":"match"}
                assert phase["paused"]==variant.endswith("mismatch")
                if variant.endswith("mismatch"):
                    from capt_runtime.aggregates.offline_probe import phase_liability
                    assert phase_liability(phase).tokens>=730
            head=store.head_sequence()
            with pytest.raises(ManifestDenied,match="HTTP_LOOKUP_CADENCE"):
                rt.execute_provider_lookup(g,c,actor=gov,command_id="duplicate")
            assert store.head_sequence()==head and len(threads)==2
        elif variant.startswith("reopen"):
            credit=variant=="reopen-credit"
            from capt_runtime.manifest_account_reopen import reopening_message
            from capt_runtime.aggregates.offline_probe import account_liability
            assert received==[body] and a["state"]=="record_wait"
            account=state["accounts"]["fixture-account"]
            held=account_liability(state,"fixture-account")
            assert account["refusal"]==("balance_refusal" if credit else "key_refusal") and held.tokens>0 and held.cost_units>0
            signer=signers[0]
            pub=signer.public_key().public_bytes_raw()
            stmt={"accountId":"fixture-account","oldCredentialIdentity":digest(b"fake-key"),
                  "newCredentialIdentity":digest(b"fake-key" if credit else b"next-name"),"refusalDigest":account["refusalDigest"],
                  "refusalGrantId":g,"ledgerSequence":store.head_sequence(),
                  "streamVersion":store.aggregate_version(STREAM),"heldTokens":held.tokens,
                  "heldCostUnits":held.cost_units,"codeCommit":COMMIT,"notBeforeEpoch":ISSUED,
                  "expiresAtEpoch":ISSUED+60,"operatorKeyDigest":digest(pub)}
            sign=lambda s:base64.b64encode(signer.sign(reopening_message(s))).decode()
            before=store.head_sequence()
            for change,reason in [
                ({"refusalDigest":digest(b"wrong-refusal")},"R0_REOPEN_REFUSAL_BINDING"),
                ({"heldTokens":held.tokens-1},"R0_REOPEN_LIABILITY"),
                ({"heldCostUnits":held.cost_units-1},"R0_REOPEN_LIABILITY"),
                ({"ledgerSequence":before-1},"R0_REOPEN_LEDGER_POSITION"),
                ({"streamVersion":stmt["streamVersion"]-1},"R0_REOPEN_LEDGER_POSITION"),
                ({"codeCommit":"f"*40},"R0_RUNNING_COMMIT"),
                ({"notBeforeEpoch":ISSUED-60,"expiresAtEpoch":ISSUED},"R0_REOPEN_TIME")]:
                bad=stmt|change
                with pytest.raises(ManifestDenied,match=reason):
                    rt.reopen_account(statement=bad,signature_b64=sign(bad),actor=gov,command_id="bad-reopen")
                assert store.head_sequence()==before
            raw=state["phases"][g]["manifestRaw"].encode()
            run_sig=base64.b64encode(signer.sign(approval_message(ApprovalContext("R0","provider-fixture",
                raw,COMMIT,g,actor[1],"fixture-account",digest(b"fake-key"),ISSUED,EXPIRES),
                operator_public_key=pub))).decode()
            with pytest.raises(ManifestDenied,match="R0_REOPEN_SIGNATURE"):
                rt.reopen_account(statement=stmt,signature_b64=run_sig,actor=gov,command_id="run-proof-as-reopen")
            new=secret
            if not credit:
                with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"):
                    rt.reopen_account(statement=stmt,signature_b64=sign(stmt),actor=gov,command_id="not-rotated")
                new=b"synthetic-rotated-"+os.urandom(32).hex().encode()
                (rt._credential_root/"provider-fixture-account.key").write_bytes(new)
                pt.register_service_credential(rt._credential_root,account_id="fixture-account",credential_name="next-name")
                rt._credential_bindings={"fixture-account":"next-name"}
            rt.reopen_account(statement=stmt,signature_b64=sign(stmt),actor=gov,command_id="reopen")
            state=store.require_state(STREAM); account=state["accounts"]["fixture-account"]
            assert account.get("refusal") is None and account["credentialIdentity"]==stmt["newCredentialIdentity"]
            assert account_liability(state,"fixture-account")==held and state["phases"][g]["paused"]
            assert len(account["reopenHistory"])==1
            with pytest.raises(ManifestDenied,match="R0_REOPEN_NO_REFUSAL"):
                rt.reopen_account(statement=stmt,signature_b64=sign(stmt),actor=gov,command_id="replay-reopen")
            with pytest.raises(ManifestDenied,match="PROBE_STOPPED"):
                rt.reserve(g,"fixture-2",actor=actor,command_id="old-grant")
            assert new.decode() not in repr(state) and digest(new) not in repr(state)
            if credit:
                rt.execute_provider_lookup(g,c,actor=gov,command_id="reconcile-old-hold")
                for thread in threads: thread.join(6)
                assert not errors and received==[body,b""]
                state=store.require_state(STREAM)
                assert state["accounts"]["fixture-account"].get("refusal") is None
                assert state["phases"][g]["paused"]
                assert account_liability(state,"fixture-account").tokens==0
        elif pause:
            assert received==[] and a["http"]["request"] is None
            assert a["receipt"] is not None
        else:
            assert received==[body] and receipt["ending"]=="valid"
            proof=a["http"]["request"]
            assert proof["tlsHost"]=="openrouter.ai" and proof["tlsPeerDigest"]==digest(der)
            assert proof["credentialIdentity"]==digest(b"fake-key")
            assert proof["connectedToSendMs"]>=0
            if variant=="connect-retry": assert len(connect_count)==2
            if variant=="dns-retry": assert len(dns_count)==2
            assert proof["publicHeaderDigest"]==digest(pt.provider_request_header(len(body)))
        assert secret.decode() not in repr(state) and digest(secret) not in repr(state)
        assert full_replay(store).aggregates[STREAM]==state


@pytest.mark.parametrize("lane",["socketpair","tcp","prestart-pause","mixed","supervised","connection-retry","connection-permanent","native"])
def test_provider_joined_99_call_cohort(tmp_path,monkeypatch,lane):
    """Three actual probe streams followed by 96 exact concurrent requests.

    Local TCP is the strongest test lane. Socketpair substitutes transport
    connection/response constructors only, retaining TLS, actual HTTP bytes,
    runtime send ownership, parsed results, and replay. No provider network.
    """
    import socket,threading,ssl,json,time
    from types import SimpleNamespace
    from capt_runtime import manifest_provider_runtime as pr,manifest_provider_transport as pt
    from capt_runtime.aggregates.offline_probe import STREAM,account_liability
    from capt_runtime.offline_probe_http import OfflineHTTPResponse
    from test_manifest_https_fixture import contexts
    from test_manifest_probe_stream import stream,frame
    with closing(EventStore(":memory:")) as store:
        rt,g,c,plan,secret,actor,gov=_reserved_provider(store,tmp_path/"private",reserve_first=lane!="supervised",native=lane=="native")
        client,server,der=contexts(tmp_path,hostname="openrouter.ai")
        server.num_tickets=0
        supervisor=None
        all_sent=threading.Event(); allow_reply=threading.Event()
        if lane=="supervised":
            from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor,BURST_ID
            supervisor=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],governance_actor_id=gov[1],compiled_plan=plan)
            supervisor.start(start_sweeper=False)
            def dispatch(op,i):
                return supervisor.dispatch({"op":op,"grantId":g,"callId":i})
        received={}; records=set(); errors=[]; threads=[]; lock=threading.Lock()
        barrier=threading.Barrier(96,timeout=45)
        by_body={row.request_bytes:int(row.invocation_id.split("-")[-1]) for row in plan.calls.values()}
        lookup_count=[]
        def peer(raw):
            n=None
            try:
                raw.settimeout(60)
                with server.wrap_socket(raw,server_side=True) as sock,sock.makefile("rb") as rd:
                    sock.settimeout(60)
                    first=rd.readline()
                    if not first:return
                    is_lookup=first.startswith(b"GET /api/v1/generation?id=gen-fixture-")
                    assert first==b"POST /api/v1/chat/completions HTTP/1.1\r\n" or (lane=="native" and is_lookup)
                    hdr={}
                    while True:
                        line=rd.readline()
                        assert line
                        if line==b"\r\n":break
                        k,v=line.split(b":",1); assert k not in hdr; hdr[k]=v.strip()
                    assert hdr[b"Authorization"]==b"Bearer "+secret and hdr[b"Host"]==b"openrouter.ai"
                    if is_lookup:
                        assert b"Content-Length" not in hdr
                        gid=first.split(b"id=",1)[1].split(b" ",1)[0]
                        n=int(gid.rsplit(b"-",1)[1])
                        with lock:
                            assert n in received and n not in records
                            records.add(n)
                        body=json.dumps({"data":{"id":gid.decode(),"model":plan.model,
                            "provider_name":"Fixture","native_tokens_prompt":71,
                            "native_tokens_completion":29,"native_tokens_reasoning":3,
                            "tokens_prompt":700,"tokens_completion":900,
                            "total_cost":0.00000001001}}).encode()
                        sock.sendall(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: "+
                                     str(len(body)).encode()+b"\r\n\r\n"+body)
                        return
                    data=rd.read(int(hdr[b"Content-Length"])); n=by_body[data]
                    with lock:
                        assert n not in received
                        received[n]=data
                    if n>3:
                        barrier.wait()
                        if lane=="supervised":
                            all_sent.set()
                            assert allow_reply.wait(30)
                        elif lane=="native":
                            # The synthetic peer has received all 96 actual
                            # POSTs. Hold every response until the 96 receipt
                            # observations are durable; this gives the report
                            # an independently controlled overlap witness.
                            deadline=time.monotonic()+30
                            while not all(store.require_state(STREAM)["phases"][g]["attempts"][f"fixture-{j}"]["http"]["request"]
                                          for j in range(4,100)):
                                assert time.monotonic()<deadline
                                time.sleep(.02)
                    gid=f"gen-fixture-{n:03}".encode()
                    raw_sse=stream(SimpleNamespace(plan=plan)).replace(b"gen-fixture-001",gid)
                    def http(status,b,ctype="application/json",extra=0):
                        return f"HTTP/1.1 {status} Fixture\r\nContent-Type: {ctype}\r\n".encode()+b"X-Generation-Id: "+gid+b"\r\n"+f"Content-Length: {len(b)+extra}\r\n\r\n".encode()+b
                    response=http(200,raw_sse,"text/event-stream")
                    if lane=="mixed":
                        def error(status,**metadata):
                            return json.dumps({"error":{"code":status,"message":"synthetic","metadata":metadata}}).encode()
                        text=frame({"id":gid.decode(),"choices":[{"delta":{"content":"hi"},"finish_reason":None}]})
                        bad=frame({"id":gid.decode(),"error":{"code":502,"message":"x"},"choices":[{"delta":{"content":""},"finish_reason":"error"}]})
                        if n==4: response=http(429,error(429,error_type="rate_limit_exceeded"))
                        elif n==5: response=http(429,error(429,error_type="rate_limit_exceeded",provider_code="rate_limited"))
                        elif n==6: response=http(502,error(502))
                        elif n==7: return
                        elif n==8: response=http(200,text,"text/event-stream",500)
                        elif n==9: response=http(200,bad,"text/event-stream")
                        elif n==10: response=http(200,text+bad,"text/event-stream")
                        elif n==11: response=http(403,error(403,error_type="content_policy_violation"))
                    sock.sendall(response)
            except (BrokenPipeError,ConnectionResetError) as exc:
                if lane not in {"prestart-pause","connection-permanent"} or n is not None: errors.append(exc)
            except BaseException as exc: errors.append(exc)
            finally: raw.close()
        def launch(raw):
            t=threading.Thread(target=peer,args=(raw,),daemon=True)
            with lock: threads.append(t)
            t.start()
        listener=None; acceptor=None
        if lane=="tcp":
            listener=socket.socket(socket.AF_INET,socket.SOCK_STREAM)
            try: listener.bind(("127.0.0.1",0))
            except PermissionError:
                listener.close()
                pytest.skip("host denies local TCP bind; 99-call joined path requires qualified isolated host")
            listener.listen(128); listener.settimeout(60)
            addr=listener.getsockname()
            def accept():
                try:
                    for _ in range(99):
                        raw,_=listener.accept(); launch(raw)
                except BaseException as exc: errors.append(exc)
            acceptor=threading.Thread(target=accept,daemon=True); acceptor.start()
            monkeypatch.setattr(pt,"_public_address",lambda f,a:(f,a)==(socket.AF_INET,addr))
            monkeypatch.setattr(pt,"_tls_context",lambda:client)
            resolution=(socket.AF_INET,addr)
        else:
            resolution=(socket.AF_INET,("1.1.1.1",443))
            connection_attempts=[]; failed_thread=[]; failed_attempts=[]
            def connect(req,resolution,*,deadline):
                with lock:
                    connection_attempts.append(1)
                    if lane=="connection-permanent" and len(connection_attempts)==4:
                        failed_thread.append(threading.get_ident())
                    failure=(lane=="connection-retry" and len(connection_attempts)==4) or (
                        lane=="connection-permanent" and failed_thread==[threading.get_ident()] and len(failed_attempts)<3)
                    if failure: failed_attempts.append(1)
                if failure: raise ConnectionResetError("synthetic burst connection failure")
                left,right=socket.socketpair()
                launch(right)
                left.settimeout(10)
                sock=client.wrap_socket(left,server_hostname="openrouter.ai")
                req._sock=sock
                assert sock.context.check_hostname and sock.context.verify_mode==ssl.CERT_REQUIRED
                req._peer={"tlsHost":sock.server_hostname,"tlsVersion":sock.version(),"tlsPeerDigest":digest(sock.getpeercert(binary_form=True))}
                req._connect_attempted=True
            monkeypatch.setattr(pt.DirectHTTPSRequest,"connect",connect)
            monkeypatch.setattr(pt,"_ProviderHTTPResponse",OfflineHTTPResponse)
        def resolve(**kw):
            lookup_count.append(1)
            return resolution
        monkeypatch.setattr(pr,"resolve_fixed_host",resolve)
        try:
            for n in range(1,4):
                i=f"fixture-{n}"
                if supervisor:
                    assert dispatch("run_probe",i)["status"]=="accepted"
                    supervisor._worker.join(10)
                    assert not supervisor._worker.is_alive()
                    result=dispatch("receipt",i)["receipt"]
                else:
                    if n>1: rt.reserve(g,i,actor=actor,command_id=f"reserve-{n}")
                    result=rt.execute_provider_request(g,i,body=plan.calls[i].request_bytes,actor=actor,command_id=f"probe-{n}")
                if lane=="native":
                    assert not result["probePassed"]
                    rt.execute_provider_lookup(g,i,actor=gov,command_id=f"record-{n}")
                    result=store.require_state(STREAM)["phases"][g]["attempts"][i]["receipt"]
                assert result["probePassed"]
            entries=tuple((f"fixture-{n}",plan.calls[f"fixture-{n}"].request_bytes) for n in range(4,100))
            if not supervisor:
                for n,(i,_) in enumerate(entries,4): rt.reserve(g,i,actor=actor,command_id=f"reserve-{n}")
                before=store.head_sequence()
                with pytest.raises(ManifestDenied,match="R0_BURST_REQUIRED"):
                    rt.execute_provider_request(g,entries[0][0],body=entries[0][1],actor=actor,command_id="single-burst")
                with pytest.raises(ManifestDenied,match="R0_BURST_BINDING"):
                    rt.execute_provider_burst(g,requests=entries[::-1],actor=actor,command_id="reversed")
                assert store.head_sequence()==before and len(lookup_count)==(6 if lane=="native" else 3)
                if lane=="native":
                    from capt_runtime.manifest_route_evidence import route_observation_report
                    report=route_observation_report(store,g)
                    assert report["highestDurablyObservedOutstandingBurstRequests"]==0
                    assert report["rows"][3]["observations"]=={}
            if lane=="prestart-pause":
                start=rt.start
                def paused_start(*a,**kw):
                    result=start(*a,**kw)
                    if a[1]=="fixture-99": rt.pause(g,actor=gov,command_id="pause-before-release")
                    return result
                monkeypatch.setattr(rt,"start",paused_start)
            if supervisor:
                assert dispatch("run_burst",BURST_ID)["status"]=="accepted"
                assert not all_sent.is_set()
                assert all_sent.wait(30)
                assert dispatch("receipt","fixture-4")["status"]=="pending"
                with pytest.raises(ManifestDenied,match="R0_IPC_WORKER_BUSY"):
                    dispatch("run_burst",BURST_ID)
                # Operator pause can commit even while all 96 possible sends
                # are outstanding; in-flight receipts remain recoverable.
                supervisor.pause()
                allow_reply.set()
                supervisor._worker.join(45)
                assert not supervisor._worker.is_alive() and not supervisor._worker_fault
                receipts=[dispatch("receipt",i)["receipt"] for i,_ in entries]
                with pytest.raises(ManifestDenied,match="R0_IPC_ALREADY_USED"):
                    dispatch("run_burst",BURST_ID)
            elif lane=="connection-permanent":
                with pytest.raises(ConnectionResetError):
                    rt.execute_provider_burst(g,requests=entries,actor=actor,command_id="burst")
                receipts=()
                assert len(failed_attempts)==3
            else:
                receipts=rt.execute_provider_burst(g,requests=entries,actor=actor,command_id="burst")
            assert len(receipts)==(0 if lane=="connection-permanent" else 96) and len(lookup_count)==(7 if lane=="native" else 4)
            if lane=="native":
                from capt_runtime.manifest_route_evidence import route_observation_report
                from capt_runtime.aggregates.offline_probe import provider_receipt
                before=route_observation_report(store,g)
                assert before["nativeRecordCounts"]=={"pending":96,"passed":3,"failed":0,"missing":0,"not_qualified":0}
                assert before["highestDurablyObservedOutstandingBurstRequests"]==96
                assert before["physicalProviderConcurrency"] is None
                assert not before["allNativeRecordChecksPassed"]
                assert provider_receipt(store.require_state(STREAM)["phases"][g],"fixture-4")["status"]=="pending"
                for i,_ in entries:
                    rt.execute_provider_lookup(g,i,actor=gov,command_id="record-"+i)
                after=route_observation_report(store,g)
                assert after["nativeRecordCounts"]["passed"]==99 and after["allNativeRecordChecksPassed"]
                assert after["routeQualification"]=="not_evaluated"
                assert not after["longGenerationAbove90000ObservedInBothCounts"]
                assert not after["precisionActuallyServed"]
                assert after["highestDurablyObservedOutstandingBurstRequests"]==before["highestDurablyObservedOutstandingBurstRequests"]
                assert len(lookup_count)==103 and records==set(range(1,100))
        finally:
            allow_reply.set()
            if supervisor: supervisor.stop(timeout=15)
            if listener is not None: listener.close()
            if acceptor is not None: acceptor.join(10)
            for t in threads: t.join(10)
        assert all(not t.is_alive() for t in threads) and not errors
        state=store.require_state(STREAM); p=state["phases"][g]
        assert len(p["dispositions"])==(96 if lane=="mixed" else 99)
        if lane=="mixed":
            from collections import Counter
            endings=Counter((a["receipt"] or {}).get("ending",a["state"]) for a in p["attempts"].values())
            assert endings=={"valid":91,"reissue_exhausted":2,"record_wait":3,"indeterminate":2,"failed":1}
            assert not p["paused"] and set(received)==set(range(1,100))
            before=account_liability(state,"fixture-account")
            rt.clock=lambda:ISSUED+600
            assert len(rt.reconcile_http_waits(actor=gov,command_id="expire"))==3
            state=store.require_state(STREAM); p=state["phases"][g]
            assert len(p["dispositions"])==99 and account_liability(state,"fixture-account")==before
        elif lane in {"prestart-pause","connection-permanent"}:
            assert set(received)=={1,2,3}
            assert all(p["dispositions"][i]=="reissue_exhausted" for i,_ in entries)
            assert all(p["attempts"][i].get("http",{}).get("request") is None for i,_ in entries)
            assert account_liability(state,"fixture-account").tokens==300
        else:
            assert set(received)==set(range(1,100)) and len(threads)==(198 if lane=="native" else 99)
            if lane=="connection-retry": assert len(connection_attempts)==100
            assert all(a["receipt"]["ending"]=="valid" for a in p["attempts"].values())
            assert all(a["http"]["request"]["connectedToSendMs"]>=0 for a in p["attempts"].values())
            assert account_liability(state,"fixture-account").tokens==(9999 if lane=="native" else 9900)
        assert secret.decode() not in repr(state) and digest(secret) not in repr(state)
        assert full_replay(store).aggregates[STREAM]==state


def test_provider_supervisor_startup_reconciles_first_admission_without_resend(tmp_path,monkeypatch):
    from capt_runtime import manifest_provider_runtime as pr
    from capt_runtime.aggregates.offline_probe import STREAM,account_liability
    from capt_runtime.manifest_provider_supervisor import ProviderPhaseSupervisor,BURST_ID
    # Emulates process death between durable first admission and worker launch.
    with closing(EventStore(":memory:")) as store:
        rt,g,c,plan,secret,actor,gov=_reserved_provider(store,tmp_path/"private")
        monkeypatch.setattr(pr,"resolve_fixed_host",lambda **kw: pytest.fail("startup must not send"))
        supervisor=ProviderPhaseSupervisor(rt,grant_id=g,actor_id=actor[1],
            governance_actor_id=gov[1],compiled_plan=plan)
        request={"op":"run_probe","grantId":g,"callId":c}
        with pytest.raises(ManifestDenied,match="R0_SUPERVISOR_STATE"):
            supervisor.dispatch(request)
        supervisor.start(start_sweeper=False)
        try:
            state=store.require_state(STREAM); p=state["phases"][g]
            assert p["paused"] and len(p["dispositions"])==99
            assert p["attempts"][c]["receipt"]["ending"]=="reissue_exhausted"
            assert account_liability(state,"fixture-account").tokens==0
            head=store.head_sequence()
            for req in (request,{"op":"run_burst","grantId":g,"callId":BURST_ID}):
                with pytest.raises(ManifestDenied,match="R0_IPC_ALREADY_USED"):
                    supervisor.dispatch(req)
            assert supervisor.dispatch(dict(request,op="receipt"))["status"]=="recorded"
            assert store.head_sequence()==head and full_replay(store).aggregates[STREAM]==state
        finally:
            assert supervisor.stop()


def test_provider_attach_requires_registered_current_key(tmp_path):
    from capt_runtime.aggregates.offline_probe import STREAM
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store)
        svc.issue_provider_probe_grant(i["requestId"],g,grant_meta("provider-grant",g,"fixture-use"),**opts)
        gov=("governance_kernel","gov-1")
        svc.provider_probe_runtime().open_account(account_id="fixture-account",token_limit=10**9,cost_limit=10**15,actor=gov,command_id="account")
        inputs={k:opts[k] for k in ("manifest_raw","signature_b64","call_bytes","prompt_bytes","settings_bytes","model_key","provider_name","expected_precision")}
        def attach():
            return svc.provider_probe_runtime().attach(grant_id=g["grantId"],actor_id="exec-cvw",actor=gov,command_id="attach",**inputs)
        head=store.head_sequence()
        with pytest.raises(ManifestDenied,match="R0_PROVIDER_CREDENTIAL_NOT_CONFIGURED"): attach()
        root=tmp_path/"private"
        secret=_scratch_credential(svc,root)
        path=root/"provider-fixture-account.key"
        path.write_bytes(b"synthetic-rotated-"+os.urandom(32).hex().encode())
        with pytest.raises(ManifestDenied,match="PROVIDER_CREDENTIAL_BINDING"): attach()
        assert store.head_sequence()==head and not store.require_state(STREAM)["phases"]
        path.write_bytes(secret)
        attach()
        state=store.require_state(STREAM)
        assert secret.decode() not in repr(state) and digest(secret) not in repr(state)
        assert full_replay(store).aggregates[STREAM]==state


def test_native_grant_and_attach_require_exact_count_sources(tmp_path):
    from capt_runtime.aggregates.offline_probe import STREAM
    with closing(EventStore(":memory:")) as store:
        svc,i,g,opts=provision(store,native=True)
        metadata=grant_meta("provider-grant",g,"fixture-use")
        head=store.head_sequence()
        with pytest.raises(ManifestDenied):
            svc.issue_provider_probe_grant(i["requestId"],g,metadata,**(opts|{"count_digest":digest(b"wrong")}))
        assert store.head_sequence()==head
        svc.issue_provider_probe_grant(i["requestId"],g,metadata,**opts)
        _scratch_credential(svc,tmp_path/"private")
        rt=svc.provider_probe_runtime()
        gov=("governance_kernel","gov-1")
        rt.open_account(account_id="fixture-account",token_limit=10**9,cost_limit=10**15,actor=gov,command_id="account")
        inputs={k:v for k,v in opts.items() if k!="use_id"}
        head=store.head_sequence()
        with pytest.raises(ManifestDenied):
            rt.attach(grant_id=g["grantId"],actor_id="exec-cvw",actor=gov,command_id="wrong-count",
                      **(inputs|{"count_file":b"wrong"}))
        assert store.head_sequence()==head
        rt.attach(grant_id=g["grantId"],actor_id="exec-cvw",actor=gov,command_id="exact-count",**inputs)
        assert full_replay(store).aggregates[STREAM]==store.require_state(STREAM)
