"""Provider-only signed phase attachment and reservation.

The host supplies a verifier configured outside the ledger. Replay validates
the embedded proof; a serving host independently rechecks the trust anchor
before any reservation. Provider starts require a service-owned authenticated direct HTTPS transport.
No caller-selected HTTP transport or callback can authorize the start.
"""
from __future__ import annotations

import base64
import http.client
import ssl
import time

from .aggregates.offline_probe import STREAM,project
from .aggregates import CapabilityAggregate,HumanApprovalAggregate
from .manifest_execution_contract import ManifestDenied, _require, digest
from .manifest_external_approval import ApprovalVerifier
from .manifest_probe_runtime import OfflineProbeRuntime,verify_bound_provider,close_transports
from .manifest_provider_authority import verify_provider_manifest
from .manifest_provider_transport import DirectHTTPSRequest,open_registered_service_credential,resolve_fixed_host,provider_lookup_header


class ProviderProbeRuntime(OfflineProbeRuntime):
    def __init__(self, service):
        verifier=service._provider_approval_verifier
        _require(type(verifier) is ApprovalVerifier and callable(service._provider_clock),
                 "R0_PROVIDER_HOST_NOT_CONFIGURED")
        super().__init__(service,running_commit=service._provider_running_commit,clock=service._provider_clock)
        self._verifier=verifier
        self._credential_root=service._provider_credential_root
        self._credential_bindings=dict(service._provider_credential_bindings)

    def _guard_grant(self,grant_id,phase,now):
        grant_stream=CapabilityAggregate.stream_id(grant_id)
        grant=self.store.require_state(grant_stream)
        approval_stream=HumanApprovalAggregate.stream_id(grant["approvalRequestId"])
        approval=self.store.require_state(approval_stream)
        m,_=project(phase["manifestRaw"])
        _require(m.get("mode")=="provider-only","R0_PROVIDER_MANIFEST_KIND")
        verify_bound_provider(grant,approval,phase,m,now,self._verifier,self.running_commit)
        return {grant_stream:self.store.aggregate_version(grant_stream),
                approval_stream:self.store.aggregate_version(approval_stream)}

    def _guard_lookup(self,grant_id,phase,attempt_id,now,*,in_flight=False):
        a=phase["attempts"][attempt_id]
        if not a.get("http",{}).get("nativeRecordWait"):
            return self._guard_grant(grant_id,phase,now)
        from .manifest_provider_authority import verify_native_lookup_authority
        from .manifest_probe_runtime import provider_replay_verifier
        grant_stream=CapabilityAggregate.stream_id(grant_id)
        grant=self.store.require_state(grant_stream)
        approval_stream=HumanApprovalAggregate.stream_id(grant["approvalRequestId"])
        approval=self.store.require_state(approval_stream)
        m,_=project(phase["manifestRaw"])
        _require(provider_replay_verifier(phase,m).key_digest==self._verifier.key_digest,
                 "R0_PROVIDER_PUBLIC_KEY")
        verify_native_lookup_authority(phase=phase,attempt_id=attempt_id,grant=grant,
            approval=approval,trusted_verifier=self._verifier,running_commit=self.running_commit,
            now_epoch=now,in_flight=in_flight)
        return {grant_stream:self.store.aggregate_version(grant_stream),
                approval_stream:self.store.aggregate_version(approval_stream)}

    def open_account(self,*,account_id,token_limit,cost_limit,actor,command_id):
        return self._apply("offline_probe_open_account",actor,command_id,{
            "eventType":"OfflineProbeAccountOpened","accountId":account_id,
            "tokenLimit":token_limit,"costLimit":cost_limit,"providerBound":True})

    def attach(self,*,grant_id,manifest_raw,signature_b64,actor_id,actor,command_id,**sources):
        m,_=project(manifest_raw.decode())
        _require(m.get("mode")=="provider-only","R0_PROVIDER_MANIFEST_KIND")
        verify_provider_manifest(manifest_raw,approval_key_digest=self._verifier.key_digest,
            expected_digest=digest(manifest_raw),manifest_id=m["manifest_id"],code_commit=self.running_commit,
            credential_identity=m["credential_identity"],account_identity=m["account_identity"],
            expires_at_epoch=m["expires_at_epoch"],max_open=m["max_open"],**sources)
        from .authority import require_authority
        require_authority("offline_probe_attach",actor[0])
        event={"eventType":"OfflineProbePhaseAttached","grantId":grant_id,
            "manifestRaw":manifest_raw.decode(),"actorId":actor_id,"nowEpoch":self._now(),
            "providerApprovalSignature":signature_b64,
            "providerApprovalPublicKey":base64.b64encode(self._verifier.public_key_bytes).decode("ascii")}
        with self.store.authority_section():
            self._guard_grant(grant_id,event,self._now())
            self._credential(m)
            return self._apply("offline_probe_attach",actor,command_id,event)

    def reopen_account(self,*,statement,signature_b64,actor,command_id):
        """One operator-signed account stop removal. Never creates authority."""
        from .authority import require_authority
        from .manifest_account_reopen import check_reopening_state,verify_reopening
        require_authority("offline_probe_reopen_account",actor[0])
        with self.store.authority_section():
            state=self.store.require_state(STREAM)
            now=self._now()
            phase=check_reopening_state(state,statement,now)
            _require(statement["ledgerSequence"]==self.store.head_sequence()
                     and statement["streamVersion"]==self.store.aggregate_version(STREAM),
                     "R0_REOPEN_LEDGER_POSITION")
            _require(statement["codeCommit"]==self.running_commit,"R0_RUNNING_COMMIT")
            m,_=project(phase["manifestRaw"])
            _require(self._verifier.key_digest==m["approval_key_digest"],"R0_REOPEN_KEY")
            verify_reopening(statement,signature_b64=signature_b64,
                             public_key=self._verifier.public_key_bytes,now=now)
            self._credential({"account_identity":statement["accountId"],
                              "credential_identity":statement["newCredentialIdentity"]})
            return self._apply("offline_probe_reopen_account",actor,command_id,{
                "eventType":"OfflineProbeAccountReopened","nowEpoch":now,
                "statement":dict(statement),"signature":signature_b64})

    def start(self,grant_id,attempt_id,*,body,actor,command_id,stream_mode=None):
        # All inherited fixture/callback entrypoints must fail before calling
        # their transport, even after a valid provider grant has been attached.
        _require(stream_mode=="provider_https_v1","R0_PROVIDER_TRANSPORT_NOT_ENABLED")
        with self._owned_streams_lock:
            t=self._owned_streams.get((grant_id,attempt_id))
            _require(type(t) is DirectHTTPSRequest and t._peer is not None
                     and not t.started and not t.closed,"R0_PROVIDER_TRANSPORT_OWNER")
        return super().start(grant_id,attempt_id,body=body,actor=actor,
                             command_id=command_id,stream_mode=stream_mode)

    def _credential(self,m):
        name=self._credential_bindings.get(m["account_identity"])
        _require(self._credential_root is not None and type(name) is str,
                 "R0_PROVIDER_CREDENTIAL_NOT_CONFIGURED")
        try:
            return open_registered_service_credential(self._credential_root,account_id=m["account_identity"],
                credential_name=name,expected_identity=m["credential_identity"])
        except OSError as exc:
            raise ManifestDenied("PROVIDER_CREDENTIAL_UNAVAILABLE") from exc

    def _guard_transport_credential(self,phase,transport):
        m,_=project(phase["manifestRaw"])
        fresh=self._credential(m)
        _require(fresh==transport._credential,"PROVIDER_CREDENTIAL_BINDING")

    def _prestart_guard(self,grant_id,attempt_id):
        from .aggregates.offline_probe import _account_fenced
        with self.store.authority_section():
            state=self.store.require_state(STREAM)
            phase=state["phases"][grant_id]
            now=self._now()
            self._guard_grant(grant_id,phase,now)
            _require(not phase["paused"] and not self._storage_fenced.is_set()
                     and not _account_fenced(state,phase["accountId"])
                     and phase["attempts"][attempt_id]["state"]=="reserved","R0_DISPATCH_FENCED")
            m,plan=project(phase["manifestRaw"])
            _require(now+plan.calls[attempt_id].execution_seconds+600<=m["expires_at_epoch"],
                     "R0_PROVIDER_EXPIRY_MARGIN")

    def _prestart_resolve(self,grant_id,attempt_id,deadline):
        for attempt in range(3):
            self._prestart_guard(grant_id,attempt_id)
            try:
                return resolve_fixed_host(deadline=min(deadline,time.monotonic()+5))
            except (OSError,ManifestDenied) as exc:
                if isinstance(exc,ManifestDenied) and str(exc)!="PROVIDER_DNS_FAILURE":
                    raise
                if attempt==2 or time.monotonic()>=deadline: raise

    def _prestart_connect(self,grant_id,attempt_id,transport,resolution,deadline):
        for attempt in range(3):
            self._prestart_guard(grant_id,attempt_id)
            try:
                transport.connect(resolution,deadline=min(deadline,time.monotonic()+10))
                transport._connected_mono=time.monotonic()
                return transport
            except OSError as exc:
                transport.close()
                # Trust failures are not transient availability failures.
                if isinstance(exc,ssl.SSLError) and not isinstance(exc,ssl.SSLEOFError):
                    raise
                if attempt==2 or time.monotonic()>=deadline: raise
                replacement=DirectHTTPSRequest(transport._credential)
                with self._owned_streams_lock:
                    _require(self._owned_streams.get((grant_id,attempt_id)) is transport,
                             "R0_PROVIDER_TRANSPORT_OWNER")
                    self._owned_streams[(grant_id,attempt_id)]=replacement
                transport=replacement

    def execute_provider_request(self,grant_id,attempt_id,*,body,actor,command_id):
        """Real direct HTTPS single-call path, only for an existing reservation.

        The trusted caller supplies bytes constructed from the pinned plan;
        no transport, address, credential or response adapter is accepted.
        No driver endpoint is exposed yet. A pre-send failure stops admission
        and retains any unknown liabilities; no automatic retry.
        """
        with self.store.authority_section():
            state=self.store.require_state(STREAM)
            p=state["phases"][grant_id]
            m,plan=project(p["manifestRaw"])
            self._guard_grant(grant_id,p,self._now())
            _require(actor==("execution_plane",p["actorId"]) and not p["paused"]
                     and not self._storage_fenced.is_set(),"R0_DISPATCH_FENCED")
            from .aggregates.offline_probe import _account_fenced
            _require(not _account_fenced(state,p["accountId"]),"R0_ACCOUNT_FENCED")
            _require(attempt_id in plan.calls and p["attempts"].get(attempt_id,{}).get("state")=="reserved",
                     "R0_RESERVATION_MISSING")
            call=plan.calls[attempt_id]
            _require(call.role=="probe","R0_BURST_REQUIRED")
            _require(type(body) is bytes and digest(body)==call.request_hash,"R0_REQUEST_DIGEST")
        transport=DirectHTTPSRequest(self._credential(m))
        owned=False
        started=False
        try:
            deadline=time.monotonic()+30
            with self._owned_streams_lock:
                _require((grant_id,attempt_id) not in self._owned_streams,"R0_PROVIDER_TRANSPORT_OWNER")
                self._owned_streams[(grant_id,attempt_id)]=transport
                owned=True
            resolution=self._prestart_resolve(grant_id,attempt_id,deadline)
            transport=self._prestart_connect(grant_id,attempt_id,transport,resolution,deadline)
            self._prestart_guard(grant_id,attempt_id)
            self.start(grant_id,attempt_id,body=body,actor=actor,command_id=command_id+"-start",
                       stream_mode="provider_https_v1")
            started=True
            return self._execute_started_http_request(grant_id,attempt_id,body=body,transport=transport,
                actor=actor,command_id=command_id,timeout=call.execution_seconds)
        except Exception as primary:
            if started or not isinstance(primary,ManifestDenied):
                self._record_worker_fault(grant_id,actor,command_id,primary)
            elif owned and not self.store.require_state(STREAM)["phases"][grant_id]["paused"]:
                self._record_worker_fault(grant_id,actor,command_id,primary)
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    current=self._owned_streams.pop((grant_id,attempt_id),None)
                if current is not None: current.close()
            transport.close()


    def execute_provider_burst(self,grant_id,*,requests,actor,command_id):
        """Exactly 96 pre-reserved rows; one DNS observation, owned TLS peers.

        No caller-supplied connection, address or response. No HTTP send
        until every TLS connection qualifies and every start is durable.
        """
        from concurrent.futures import ThreadPoolExecutor
        from .aggregates.offline_probe import _account_fenced
        from .manifest_provider_transport import provider_request_header
        entries=tuple(requests)
        with self.store.authority_section():
            state=self.store.require_state(STREAM)
            p=state["phases"][grant_id]
            m,plan=project(p["manifestRaw"])
            self._guard_grant(grant_id,p,self._now())
            _require(actor==("execution_plane",p["actorId"]) and not p["paused"]
                     and not self._storage_fenced.is_set(),"R0_DISPATCH_FENCED")
            _require(not _account_fenced(state,p["accountId"]),"R0_ACCOUNT_FENCED")
            expected=tuple(c for c in sorted(plan.calls.values(),key=lambda c:c.sequence) if c.role!="probe")
            _require(len(entries)==len(expected)==96 and m["max_open"]==96,"R0_BURST_SIZE")
            _require(all(type(entry) is tuple and len(entry)==2 for entry in entries),"R0_BURST_ENTRY")
            for (i,body),c in zip(entries,expected):
                _require(i==c.invocation_id and type(body) is bytes and digest(body)==c.request_hash
                         and p["attempts"].get(i,{}).get("state")=="reserved","R0_BURST_BINDING")
                provider_request_header(len(body))
        credential=self._credential(m)
        owned_entries=tuple((i,body,DirectHTTPSRequest(credential)) for i,body in entries)
        owned=False
        try:
            with self._owned_streams_lock:
                _require(all((grant_id,i) not in self._owned_streams for i,_,_ in owned_entries),
                         "R0_PROVIDER_TRANSPORT_OWNER")
                self._owned_streams.update({(grant_id,i):t for i,_,t in owned_entries})
                owned=True
            deadline=time.monotonic()+30
            resolution=self._prestart_resolve(grant_id,owned_entries[0][0],deadline)
            with ThreadPoolExecutor(max_workers=96) as pool:
                tasks=[pool.submit(self._prestart_connect,grant_id,i,t,resolution,deadline) for i,_,t in owned_entries]
                qualified=tuple((i,body,task.result()) for (i,body,_),task in zip(owned_entries,tasks))
            return self._execute_burst(grant_id,requests=qualified,actor=actor,
                                       command_id=command_id,https=True,provider=True)
        except Exception as primary:
            if owned:
                self._record_worker_fault(grant_id,actor,command_id+"-provider-burst",primary)
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    remaining=[self._owned_streams.pop((grant_id,i),None) for i,_,_ in owned_entries]
                close_transports(t for t in remaining if t is not None)
            close_transports(t for _,_,t in owned_entries)

    def execute_provider_lookup(self,grant_id,attempt_id,*,actor,command_id):
        """Exact read-only GET for a ledger-owned generation, never caller-selected.

        A paused phase can reconcile an existing hold. A signed native record
        policy narrowly permits owned successful-record GETs until their own
        cutoff, including after expiry. Revoked grants remain fenced. Legacy
        grants retain their original time fence.
        No retry or fallback within this method.
        """
        _require(actor[0]=="governance_kernel","HTTP_LOOKUP_AUTHORITY")
        def eligible():
            state=self.store.require_state(STREAM)
            p=state["phases"][grant_id]
            a=p["attempts"][attempt_id]
            h=a.get("http",{})
            w=h.get("wait")
            now=self._now()
            _require(not self._storage_fenced.is_set(),"R0_STORAGE_FENCED")
            self._guard_lookup(grant_id,p,attempt_id,now)
            from .aggregates.offline_probe import _successful_lookup_id
            success_id=_successful_lookup_id(a)
            generation=w["generation_id"] if w else success_id
            _require(h.get("providerTransport") and h.get("lookupRequired")
                     and generation and h["request"],"HTTP_LOOKUP_STATE")
            entries=h["lookupAttempts"]
            _require(h.get("nativeRecordWait") is not None or not success_id or not entries,
                     "HTTP_LOOKUP_CADENCE")
            _require(len(entries)<256 and (not entries or
                     (entries[-1]["outcome"] is not None and now>=entries[-1]["epoch"]+5)),
                     "HTTP_LOOKUP_CADENCE")
            return p,h,generation,len(entries)+1
        with self.store.authority_section():
            p,h,generation,seq=eligible()
            m,_=project(p["manifestRaw"])
        transport=DirectHTTPSRequest(self._credential(m))
        owned=False
        durable=False
        try:
            deadline=time.monotonic()+5
            transport.connect(resolve_fixed_host(deadline=deadline),deadline=deadline)
            with self._owned_streams_lock:
                _require((grant_id,attempt_id) not in self._owned_lookups,"HTTP_LOOKUP_OWNER")
                self._owned_lookups[(grant_id,attempt_id)]=transport
                owned=True
            with self.store.authority_section():
                _,h,fresh_id,fresh_seq=eligible()
                _require((fresh_id,fresh_seq)==(generation,seq),"HTTP_LOOKUP_STATE")
                transport._lookup_start={
                    "lookupSequence":seq,"lookupRequestDigest":digest(generation.encode()),
                    "publicHeaderDigest":digest(provider_lookup_header(generation)),
                    "accountIdentity":transport._credential.account_id,
                    "credentialIdentity":transport._credential.identity,**transport._peer}
                self._http_event(grant_id,attempt_id,"lookup_start",actor=actor,
                    command_id=command_id+"-start",**transport._lookup_start)
                durable=True
                # Same authority section prevents grant revocation between the
                # final verified check and the possible-send first syscall.
                begin_ok=False
                try:
                    fresh_phase=self.store.require_state(STREAM)["phases"][grant_id]
                    self._guard_lookup(grant_id,fresh_phase,attempt_id,self._now(),in_flight=True)
                    self._guard_transport_credential(fresh_phase,transport)
                    transport.begin(generation=generation,deadline=deadline)
                    begin_ok=True
                except (ManifestDenied,OSError,TimeoutError):
                    pass
            status,raw,complete=None,b"",False
            if begin_ok:
                try:
                    proof=transport.finish()
                    _require(proof["requestDigest"]==digest(generation.encode())
                         and proof["requestBytes"]==0
                         and all(proof[k]==transport._lookup_start[k] for k in
                             ("publicHeaderDigest","accountIdentity","credentialIdentity","tlsHost","tlsVersion","tlsPeerDigest")),
                         "HTTP_LOOKUP_IDENTITY")
                    response=transport.response()
                    try:
                        response.read_head(clock=self._now)
                        raw,complete=response.read_bounded_body()
                    except (ManifestDenied,OSError,http.client.HTTPException,ValueError):
                        pass
                    finally:
                        if response.observed_head is not None: status=response.observed_head.status
                        response.close()
                except (ManifestDenied,OSError,http.client.HTTPException,ValueError):
                    pass
            if transport._credential.secret in raw:
                raw,complete=b"",False
            transport.close()
            transport._lookup_observation={"lookupSequence":seq,"lookupStatus":status,
                "dataBase64":base64.b64encode(raw).decode(),"bodyComplete":complete}
            self._http_event(grant_id,attempt_id,"lookup_result",actor=actor,
                command_id=command_id+"-result",**transport._lookup_observation)
            return self.store.require_state(STREAM)["phases"][grant_id]["attempts"][attempt_id]["http"]["lookupAttempts"][-1]
        except Exception:
            if durable:
                self._storage_fenced.set()
            raise
        finally:
            if owned:
                with self._owned_streams_lock:
                    self._owned_lookups.pop((grant_id,attempt_id),None)
            transport.close()
