"""Explicit provider R0 service entrypoint; no implicit provisioning.

The operator must independently qualify the host, source, account, exclusive
service identity and private state. No setup, grant, account registration,
credential creation, or install is performed by this program.
"""
from __future__ import annotations

import argparse
from contextlib import contextmanager
import fcntl
import errno
import json
import os
from pathlib import Path
import signal
import socket
import stat
import subprocess
import sys
from threading import Event
import time

from .aggregates.offline_probe import STREAM,project
from .manifest_execution_contract import ManifestDenied,_require
from .manifest_external_approval import ApprovalVerifier
from .manifest_probe_driver import _unique
from .manifest_provider_authority import NATIVE_KIND, require_study_model_names
from .manifest_probe_ipc import _private_path,bind_listener,require_distinct_identity,serve_connection
from .manifest_provider_supervisor import ProviderPhaseSupervisor
from .manifest_route_probe import compile_probe_plan
from .replay import full_replay
from .services import RuntimeService
from .store import EventStore

MARKER=b"manhattan-r0-provider-v1\n"
CONFIG_FIELDS=frozenset({"runningCommit","operatorKeyDigest","credentialRoot","credentialName",
    "grantId","actorId","governanceActorId","driverUid","socketGid","socketPath","modelKey","providerName","precision"})


def _read_private(root,name,maximum):
    p=root/name
    _private_path(p,directory=False)
    fd=os.open(p,os.O_RDONLY|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd)
        _require(stat.S_ISREG(s.st_mode) and s.st_uid==os.geteuid() and s.st_nlink==1
                 and not s.st_mode&0o077 and 0<s.st_size<=maximum,"R0_SERVICE_PRIVATE_FILE")
        data=os.read(fd,maximum+1)
        _require(len(data)==s.st_size,"R0_SERVICE_PRIVATE_FILE")
        return data
    finally: os.close(fd)


@contextmanager
def exclusive_provider_state(state_dir):
    """Lock a pre-existing private inode before opening the dedicated ledger."""
    root=_private_path(state_dir,directory=True)
    _require(os.geteuid()!=0 and os.getuid()==os.geteuid(),"R0_SERVICE_IDENTITY")
    lock=root/"service.lock"
    _private_path(lock,directory=False)
    fd=os.open(lock,os.O_RDWR|os.O_NOFOLLOW|os.O_NONBLOCK)
    try:
        s=os.fstat(fd)
        _require(stat.S_ISREG(s.st_mode) and s.st_uid==os.geteuid() and s.st_nlink==1
                 and not s.st_mode&0o077,"R0_SERVICE_LOCK")
        try: fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError as exc: raise ManifestDenied("R0_SERVICE_ALREADY_OWNED") from exc
        _require((lock.stat().st_dev,lock.stat().st_ino)==(s.st_dev,s.st_ino),"R0_SERVICE_LOCK")
        _require(_read_private(root,"PROVIDER-MANHATTAN",len(MARKER))==MARKER,"R0_SERVICE_MARKER")
        yield root
    finally: os.close(fd)


def open_provider_store(root):
    """Already-provisioned dedicated store only; no fallback to standard state."""
    key=_read_private(root,"ledger.key",32)
    _require(len(key)==32,"R0_SERVICE_LEDGER_KEY")
    db=_private_path(root/"ledger.sqlite3",directory=False)
    _require(db.stat().st_nlink==1 and db.stat().st_size>0,"R0_SERVICE_LEDGER_FILE")
    for suffix in ("-wal","-shm","-journal"):
        p=Path(str(db)+suffix)
        if p.exists() or p.is_symlink():
            _private_path(p,directory=False)
            _require(p.stat().st_nlink==1,"R0_SERVICE_LEDGER_FILE")
    return EventStore(str(db),explicit_state_key=key)


def verify_running_source(expected):
    """Source-checkout lane only. Installed-wheel deployment needs its own proof."""
    root=Path(__file__).resolve().parents[1]
    git="/usr/bin/git"
    env={"PATH":"/usr/bin:/bin","GIT_CONFIG_NOSYSTEM":"1","GIT_CONFIG_GLOBAL":"/dev/null",
         "GIT_OPTIONAL_LOCKS":"0"}
    trust=[]
    if root.stat().st_uid==0 and os.geteuid()!=0:
        # Git's ownership exception is exact and local to this invocation.
        # Do not trust a service-writable checkout or symlinked metadata.
        for ancestor in (root,*root.parents):
            st=ancestor.lstat()
            _require(stat.S_ISDIR(st.st_mode) and st.st_uid==0 and not st.st_mode&0o022,
                     "R0_RUNNING_SOURCE_OWNERSHIP")
        _require((root/".git").is_dir() and not (root/".git").is_symlink(),
                 "R0_RUNNING_SOURCE_OWNERSHIP")
        def walk_error(exc):
            raise ManifestDenied("R0_RUNNING_SOURCE_OWNERSHIP") from exc
        for directory,dirs,files in os.walk(root,followlinks=False,onerror=walk_error):
            for name in dirs+files:
                st=(Path(directory)/name).lstat()
                _require(st.st_uid==0 and not st.st_mode&0o022 and
                         (stat.S_ISDIR(st.st_mode) or stat.S_ISREG(st.st_mode)),
                         "R0_RUNNING_SOURCE_OWNERSHIP")
        trust=["-c","safe.directory="+str(root)]
    def query(*args):
        return subprocess.run([git,*trust,"-C",str(root),*args],env=env,check=True,
                              stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=10).stdout
    _require(query("rev-parse","HEAD").decode().strip()==expected,"R0_RUNNING_COMMIT")
    _require(query("status","--porcelain","--untracked-files=all")==b"","R0_RUNNING_SOURCE_DIRTY")
    _require(query("rev-parse","--show-toplevel").decode().strip()==str(root),"R0_RUNNING_SOURCE_ROOT")


def _verified_snapshots(store):
    with store.authority_section():
        replay=full_replay(store)
        actual={i:v for i,_,v in store.all_aggregates()}
        _require(actual==replay.versions and all(store.require_state(i)==state
                 for i,state in replay.aggregates.items()),"R0_SERVICE_REPLAY_MISMATCH")


def load_supervisor(root,store):
    config=json.loads(_read_private(root,"provider-service.json",65536),object_pairs_hook=_unique)
    _require(type(config) is dict and set(config)==CONFIG_FIELDS,"R0_SERVICE_CONFIG")
    require_distinct_identity(config["driverUid"])
    verify_running_source(config["runningCommit"])
    _verified_snapshots(store)
    state=store.require_state(STREAM)
    phase=state["phases"].get(config["grantId"])
    _require(phase is not None,"R0_SERVICE_PHASE")
    m,_=project(phase["manifestRaw"])
    _require(m.get("schema")==NATIVE_KIND,"R0_SERVICE_NATIVE_MANIFEST_REQUIRED")
    _require(m.get("mode")=="provider-only" and m["code_commit"]==config["runningCommit"],
             "R0_SERVICE_PHASE")
    verifier=ApprovalVerifier(trusted_public_key=_read_private(root,"operator.pub",32),
                              expected_key_digest=config["operatorKeyDigest"])
    plan=compile_probe_plan(call_bytes=_read_private(root,"r0-calls.csv",32*1024*1024),
        prompt_bytes=_read_private(root,"r0-prompts.jsonl",32*1024*1024),
        settings_bytes=_read_private(root,"r0-settings.json",1024*1024),
        expected_call_hash=m["call_source"],expected_prompt_hash=m["prompt_source"],
        expected_settings_hash=m["settings_source"],model_key=config["modelKey"],
        provider_name=config["providerName"],expected_precision=config["precision"],
        accepted_model_names=tuple(m["accepted_model_names"]),deadline_ceiling_seconds=m["deadline_ceiling_seconds"])
    require_study_model_names(plan)
    service=RuntimeService(store,provider_approval_verifier=verifier,
        provider_running_commit=config["runningCommit"],provider_clock=lambda:int(time.time()),
        provider_credential_root=Path(config["credentialRoot"]),
        provider_credential_bindings={m["account_identity"]:config["credentialName"]})
    runtime=service.provider_probe_runtime()
    # Recovery may be owed even after expiry. Verify the independent host
    # pin first; active grant and credential checks follow recovery.
    _require(verifier.key_digest==m["approval_key_digest"],"R0_PROVIDER_APPROVAL_KEY")
    supervisor=ProviderPhaseSupervisor(runtime,grant_id=config["grantId"],actor_id=config["actorId"],
        governance_actor_id=config["governanceActorId"],compiled_plan=plan,collect_success_records=True)
    return config,supervisor


def remove_stale_listener(socket_path, *, socket_gid):
    """Only under the exclusive service-state lock, before a new bind.

    Refuse ambiguous path types, owners, group, permissions, live peers or
    changed inode fingerprints. The server-owned parent is not writable by
    the driver. The isolated host must verify ACL/ancestor safety separately.
    """
    path=Path(socket_path)
    parent=path.parent
    _require(path.is_absolute() and parent.resolve(strict=True)==parent,"R0_IPC_SOCKET_PATH")
    st=parent.lstat()
    _require(stat.S_ISDIR(st.st_mode) and st.st_uid==os.geteuid()
             and not st.st_mode&0o022,"R0_IPC_SOCKET_DIR")
    try:
        before=path.lstat()
    except FileNotFoundError:
        return False
    _require(stat.S_ISSOCK(before.st_mode) and before.st_uid==os.geteuid()
             and before.st_gid==socket_gid and stat.S_IMODE(before.st_mode)==0o660,
             "R0_SERVICE_STALE_SOCKET")
    with socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as probe:
        probe.settimeout(.25)
        _require(probe.connect_ex(str(path))==errno.ECONNREFUSED,"R0_SERVICE_SOCKET_ACTIVE")
    def fingerprint(s):
        return (s.st_dev,s.st_ino,s.st_mode,s.st_uid,s.st_gid,s.st_ctime_ns)
    _require(fingerprint(path.lstat())==fingerprint(before)
             and (parent.lstat().st_dev,parent.lstat().st_ino)==(st.st_dev,st.st_ino),
             "R0_SERVICE_SOCKET_CHANGED")
    path.unlink()
    return True


def reconcile_expired(supervisor, stopping):
    """No driver listener or POST authority after expiry, even on restart."""
    while not stopping.is_set():
        phase=supervisor._phase()
        if not any(a.get("http",{}).get("nativeRecordWait",{}).get("outcome")=="pending"
                   or a["state"]=="record_wait" for a in phase["attempts"].values()):
            return
        supervisor.sweep_once()
        stopping.wait(1)


def serve(state_dir):
    """Startup/recovery before listener; operator pause via local SIGUSR1."""
    stopping=Event(); pausing=Event()
    old={sig:signal.signal(sig,handler) for sig,handler in (
        (signal.SIGTERM,lambda *_:stopping.set()),(signal.SIGINT,lambda *_:stopping.set()),
        (signal.SIGUSR1,lambda *_:pausing.set()))}
    try:
        with exclusive_provider_state(state_dir) as root:
            store=open_provider_store(root)
            supervisor=None; listener=None; identity=None
            try:
                config,supervisor=load_supervisor(root,store)
                supervisor.start(start_sweeper=False)
                _verified_snapshots(store)
                phase=supervisor._phase(); runtime=supervisor.runtime
                manifest,_=project(phase["manifestRaw"])
                if (manifest.get("native_count_binding") is not None
                        and runtime._now()>=manifest["expires_at_epoch"]):
                    reconcile_expired(supervisor,stopping)
                    return
                runtime._guard_grant(config["grantId"],phase,runtime._now())
                runtime._credential(manifest)
                remove_stale_listener(config["socketPath"],socket_gid=config["socketGid"])
                listener=bind_listener(config["socketPath"],driver_uid=config["driverUid"],socket_gid=config["socketGid"])
                p=Path(config["socketPath"]); s=p.lstat(); identity=(s.st_dev,s.st_ino)
                listener.settimeout(.25)
                supervisor.start_sweeper()
                while not stopping.is_set():
                    if pausing.is_set():
                        pausing.clear()
                        if not supervisor._phase()["paused"]: supervisor.pause()
                    try: conn,_=listener.accept()
                    except socket.timeout: continue
                    serve_connection(conn,supervisor,driver_uid=config["driverUid"])
            finally:
                try:
                    if listener is not None:
                        listener.close()
                        try:
                            s=p.lstat()
                            if (s.st_dev,s.st_ino)==identity and stat.S_ISSOCK(s.st_mode): p.unlink()
                        except FileNotFoundError:
                            pass
                finally:
                    try:
                        if supervisor is not None:
                            try:
                                supervisor.stop(timeout=10)
                            finally:
                                # Even if pause/cleanup fails, never release
                                # the ledger lock while a worker may write.
                                for t in (supervisor._worker,supervisor._sweeper):
                                    if t is not None and t.ident is not None:t.join()
                    finally:
                        store.close()
    finally:
        for sig,handler in old.items():signal.signal(sig,handler)


def main():
    parser=argparse.ArgumentParser(description="Run an already-authorized, isolated Manhattan provider R0 service")
    parser.add_argument("--state-dir",required=True)
    args=parser.parse_args()
    try: serve(args.state_dir)
    except Exception as exc:
        print("CAPT R0 service refused/stopped: "+type(exc).__name__,file=sys.stderr)
        return 1
    return 0


if __name__=="__main__":
    raise SystemExit(main())
