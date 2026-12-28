"""Trusted host controller for one exact provider R0 phase.

No server is bound here. The host must establish exclusive process/ledger
ownership and the distinct-UID listener before exposing the driver seam.
Startup recovery precedes admission, and a driver never supplies a body,
destination, credential, transport, generation ID or grant proof.
"""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from threading import Event,Lock,Thread
from types import MappingProxyType
import uuid
import time

from .aggregates.offline_probe import STREAM,project
from .manifest_execution_contract import ManifestDenied,_require,_string,digest
from .manifest_provider_authority import provider_manifest_bytes
from .manifest_provider_runtime import ProviderProbeRuntime

BURST_ID="r0-burst"


class ProviderPhaseSupervisor:
    def __init__(self,runtime,*,grant_id,actor_id,governance_actor_id,compiled_plan,collect_success_records=False):
        _require(type(runtime) is ProviderProbeRuntime,"R0_PROVIDER_RUNTIME_REQUIRED")
        self.runtime=runtime
        self.grant_id=_string(grant_id)
        self.actor=("execution_plane",_string(actor_id))
        self.governance=("governance_kernel",_string(governance_actor_id))
        p=runtime.store.require_state(STREAM)["phases"][grant_id]
        m,_=project(p["manifestRaw"])
        _require(m.get("mode")=="provider-only" and p["actorId"]==actor_id
                 and m["code_commit"]==runtime.running_commit,"R0_IPC_BINDING")
        exact=provider_manifest_bytes(compiled_plan,approval_key_digest=m["approval_key_digest"],
            manifest_id=m["manifest_id"],code_commit=m["code_commit"],credential_identity=m["credential_identity"],
            account_identity=m["account_identity"],expires_at_epoch=m["expires_at_epoch"],max_open=m["max_open"],
            count_binding=m.get("native_count_binding"))
        _require(exact==p["manifestRaw"].encode(),"R0_IPC_BINDING")
        self.calls=MappingProxyType(dict(compiled_plan.calls))
        _require(BURST_ID not in self.calls and all(type(c.request_bytes) is bytes and digest(c.request_bytes)==c.request_hash
                 for c in self.calls.values()),"R0_IPC_BODY_BINDING")
        self.burst=tuple((c.invocation_id,c.request_bytes) for c in
                         sorted(self.calls.values(),key=lambda c:c.sequence) if c.role!="probe")
        _require(len(self.burst)==96,"R0_BURST_SIZE")
        self._lock=Lock()
        self._sweep_lock=Lock()
        self._stopping=Event()
        self._ready=False
        self._worker=None
        self._sweeper=None
        self._worker_fault=None
        self._last_lookup_attempt={}
        _require(type(collect_success_records) is bool,"R0_SUCCESS_LOOKUP_MODE")
        self._collect_success_records=collect_success_records or m.get("native_count_binding") is not None
        self._success_preconnect_attempts={}

    def _phase(self):
        return self.runtime.store.require_state(STREAM)["phases"][self.grant_id]

    def start(self,*,start_sweeper=True):
        """Trusted host only: prior process quiescence is an external prerequisite."""
        with self._lock:
            _require(not self._ready and not self._stopping.is_set(),"R0_SUPERVISOR_STATE")
            self.runtime.reconcile_startup(actor=self.governance,command_id="startup-"+uuid.uuid4().hex)
            self._ready=True
            if start_sweeper:self._start_sweeper_locked()

    def _start_sweeper_locked(self):
        _require(self._ready and self._sweeper is None and not self._stopping.is_set(),
                 "R0_SUPERVISOR_STATE")
        self._sweeper=Thread(target=self._sweep_loop,name="capt-provider-sweep",daemon=True)
        self._sweeper.start()

    def start_sweeper(self):
        with self._lock:self._start_sweeper_locked()

    def dispatch(self,request):
        _require(type(request) is dict and set(request)=={"op","grantId","callId"},"R0_IPC_FIELDS")
        op=request["op"]
        i=_string(request["callId"])
        _require(request["grantId"]==self.grant_id,"R0_IPC_BINDING")
        _require(self._ready and not self._stopping.is_set(),"R0_SUPERVISOR_STATE")
        if op=="receipt":
            _require(i in self.calls,"R0_IPC_BINDING")
            p=self._phase()
            a=p["attempts"].get(i)
            disposition=p["dispositions"].get(i)
            n=a.get("http",{}).get("nativeRecordWait") if a else None
            waiting=bool(n and n["outcome"]=="pending" and self.calls[i].role=="probe")
            return {"status":"recorded" if disposition is not None and not waiting else "pending",
                    "receipt":a["receipt"] if a else None,"disposition":disposition}
        _require(op in {"run_probe","run_burst"},"R0_IPC_OP")
        if op=="run_probe":
            _require(i in self.calls and self.calls[i].role=="probe","R0_IPC_BINDING")
            entries=((i,self.calls[i].request_bytes),)
        else:
            _require(i==BURST_ID,"R0_IPC_BINDING")
            entries=self.burst
        with self._lock:
            _require(self._ready and not self._stopping.is_set()
                     and not self.runtime._storage_fenced.is_set(),"R0_SUPERVISOR_STATE")
            _require(self._worker is None or not self._worker.is_alive(),"R0_IPC_WORKER_BUSY")
            p=self._phase()
            _require(all(j not in p["attempts"] and j not in p["dispositions"] for j,_ in entries),
                     "R0_IPC_ALREADY_USED")
            command="provider-ipc-"+uuid.uuid4().hex
            # One durable first reservation is the nonrepeatable admission
            # witness, *before* returning to the caller or starting a thread.
            # If the host dies after this point, startup conservatively
            # disposes the whole phase; it cannot re-admit the burst.
            self.runtime.reserve(self.grant_id,entries[0][0],actor=self.actor,command_id=command+"-reserve-0")
            try:
                self._worker=Thread(target=self._run,args=(entries,command),name="capt-provider-phase-worker",daemon=False)
                self._worker.start()
            except BaseException as exc:
                self.runtime._record_worker_fault(self.grant_id,self.actor,command+"-launch",exc)
                raise
        return {"status":"accepted","receipt":None,"disposition":None}

    def _run(self,entries,command):
        try:
            for n,(i,_) in enumerate(entries[1:],1):
                self.runtime.reserve(self.grant_id,i,actor=self.actor,command_id=command+"-reserve-"+str(n))
            if len(entries)==1:
                i,body=entries[0]
                self.runtime.execute_provider_request(self.grant_id,i,body=body,actor=self.actor,command_id=command)
            else:
                self.runtime.execute_provider_burst(self.grant_id,requests=entries,actor=self.actor,command_id=command)
        except BaseException as exc:
            if isinstance(exc,ManifestDenied):
                try:
                    if self._phase()["paused"]:
                        return
                except Exception:
                    pass
            # Keep the durable liabilities and fence the supervisor. Receipt
            # access remains available. Never return an exception message.
            self._worker_fault=type(exc).__name__
            self.runtime._record_worker_fault(self.grant_id,self.actor,command+"-worker",exc)

    def pause(self):
        """Trusted governance-side host action; never part of driver dispatch."""
        _require(self._ready,"R0_SUPERVISOR_STATE")
        return self.runtime.pause(self.grant_id,actor=self.governance,command_id="provider-pause-"+uuid.uuid4().hex)

    def sweep_once(self):
        """Bounded error reconciliation and optional successful-record evidence."""
        with self._sweep_lock:
            command="provider-sweep-"+uuid.uuid4().hex
            self.runtime.reconcile_phase_ends(actor=self.governance,command_id=command+"-phase")
            self.runtime.reconcile_http_waits(actor=self.governance,command_id=command+"-expiry")
            if self._stopping.is_set() or self.runtime._storage_fenced.is_set():
                return ()
            p=self._phase(); now=self.runtime._now()
            m,_=project(p["manifestRaw"])
            if m.get("native_count_binding") is None:
                try:
                    self.runtime._guard_grant(self.grant_id,p,now)
                except ManifestDenied:
                    return ()
            due=[]
            monotonic=time.monotonic()
            for i,a in p["attempts"].items():
                h=a.get("http",{}); w=h.get("wait")
                if not h.get("providerTransport"):continue
                entries=h["lookupAttempts"]
                from .aggregates.offline_probe import _successful_lookup_id
                n=h.get("nativeRecordWait")
                if n is not None:
                    if not (n["outcome"]=="pending" and not n["in_flight"]
                            and now<n["ended_epoch"]+600):continue
                    if monotonic<self._last_lookup_attempt.get(i,-float("inf"))+5:continue
                    if n["last_start_epoch"] is not None and now<n["last_start_epoch"]+5:continue
                    due.append(i)
                    self._last_lookup_attempt[i]=monotonic
                    continue
                success=bool(self._collect_success_records and _successful_lookup_id(a) and not entries)
                if success:
                    # At most three connection attempts per supervisor before
                    # any durable GET start. Once a start is observed, never
                    # issue another successful-record GET for this call.
                    if self._success_preconnect_attempts.get(i,0)>=3:continue
                    if monotonic<self._last_lookup_attempt.get(i,-float("inf"))+5:continue
                    self._success_preconnect_attempts[i]=self._success_preconnect_attempts.get(i,0)+1
                elif not (a["state"]=="record_wait" and w and w["generation_id"] and now<w["cutoff_epoch"]):
                    continue
                if (monotonic>=self._last_lookup_attempt.get(i,-float("inf"))+5
                    and len(entries)<256 and (not entries or
                    (entries[-1]["outcome"] is not None and now>=entries[-1]["epoch"]+5))):
                    due.append(i)
                    self._last_lookup_attempt[i]=monotonic
            def reconcile(i):
                try:
                    self.runtime.execute_provider_lookup(self.grant_id,i,actor=self.governance,
                                                        command_id=command+"-"+i)
                    return i,"observed"
                except (ManifestDenied,OSError,TimeoutError):
                    return i,"unavailable"
            # At most 16 workers, single bounded GET each; no caller injection.
            with ThreadPoolExecutor(max_workers=16) as pool:
                return tuple(pool.map(reconcile,due))

    def _sweep_loop(self):
        while not self._stopping.is_set():
            try:
                self.sweep_once()
            except BaseException as exc:
                self._worker_fault=type(exc).__name__
                self.runtime._record_worker_fault(self.grant_id,self.governance,"sweep-fault-"+uuid.uuid4().hex,exc)
                return
            self._stopping.wait(1)

    def stop(self,*,timeout=10):
        """Fence admission and wait boundedly. Never claim cancelled workers."""
        with self._lock:
            self._stopping.set()
            worker=self._worker
        if worker is not None and worker.is_alive():
            try:
                self.pause()
            except ManifestDenied:
                pass
        for t in (self._worker,self._sweeper):
            if t is not None and t.ident is not None:t.join(timeout)
        return all(t is None or not t.is_alive() for t in (self._worker,self._sweeper))
