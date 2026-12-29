"""Trusted host-side P1a validator invocation; no provider or checker calls.

The service, not the driver, configures the immutable source root, model and
operator-attested checker program digest. Signed source commitments are
checked before any delivered code executes. Root-owned deployment and pinned
wheel installation remain independent host qualification requirements.
"""
from dataclasses import dataclass
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys

from .manifest_execution_contract import ManifestDenied, _require
from .manifest_phase_sources import verify_tokenizer, verify_validator, _json_object

# The child loads only the exact source bytes already checked by the parent,
# not an import from the current directory or a potentially stale pyc.
_WORKER = r'''
import importlib.metadata, json, sys, types
job=json.load(sys.stdin)
def load(name, file, text):
    mod=types.ModuleType(name)
    mod.__file__=file
    sys.modules[name]=mod
    exec(compile(text,file,"exec"),mod.__dict__)
    return mod
root=job["root"]
v=load("manhattan_validator",root+"/phase0/manhattan_validator.py",job["validator"])
s=load("p1a_settle",root+"/p1a-parts/p1a_settle.py",job["settle"])
t=load("manhattan_tokens",root+"/phase0/manhattan_tokens.py",job["tokens"])
observed=[]
def count(text):
    for name, version in (("tokenizers","0.23.3"),("tiktoken","0.14.0"),("regex","2026.12.31")):
        if importlib.metadata.version(name)!=version:
            raise RuntimeError("pinned dependency mismatch")
    counter=t.counter(job["model"])
    if counter(t.REFERENCE)!={"DSV41F":25,"GLM53F":26,"QW35B":32}[job["model"]]:
        raise RuntimeError("reference count mismatch")
    n=counter(text)
    observed.append(n)
    return n
try:
    result=s.settle(job["visible"],count)
except v.TokenizerFault:
    out={"status":"tokenizer_fault","artifact":None,"tokens":None}
else:
    out={"status":"valid" if result.valid else "invalid",
         "artifact":result.artifact,"tokens":result.tokens if result.valid else (observed[-1] if observed else None)}
print(json.dumps(out,ensure_ascii=True,allow_nan=False))
'''


def _root_file(path: Path) -> bytes:
    """No symlinks, non-root owners or group/world-writable ancestors.

    This relies on the trusted OS/root boundary; it does not attest root.
    """
    _require(path.is_absolute() and path == path.resolve(), "MEA_VALIDATOR_PATH")
    for entry in (path, *path.parents):
        st=entry.lstat()
        _require(st.st_uid==0 and not st.st_mode & 0o022 and not stat.S_ISLNK(st.st_mode),
                 "MEA_VALIDATOR_CUSTODY")
        _require(stat.S_ISREG(st.st_mode) if entry==path else stat.S_ISDIR(st.st_mode),
                 "MEA_VALIDATOR_PATH")
    with path.open("rb") as handle:
        _require(os.fstat(handle.fileno()).st_size <= 64*1024*1024, "MEA_VALIDATOR_FILE_BOUND")
        return handle.read()


def run_verified_worker(job):
    """Internal process protocol. Not a source or result attestation by itself."""
    try:
        result=subprocess.run([sys.executable,"-I","-B","-c",_WORKER],
            input=json.dumps(job,ensure_ascii=True),text=True,encoding="utf-8",
            env={"PATH":os.defpath},cwd="/",capture_output=True,timeout=60,check=False)
    except (OSError,subprocess.TimeoutExpired) as exc:
        raise ManifestDenied("MEA_VALIDATOR_WORKER_UNAVAILABLE") from exc
    _require(result.returncode==0 and len(result.stdout)<=256*1024,"MEA_VALIDATOR_WORKER_FAILED")
    try:
        out=json.loads(result.stdout)
    except (ValueError,RecursionError) as exc:
        raise ManifestDenied("MEA_VALIDATOR_WORKER_RESPONSE") from exc
    _require(type(out) is dict and set(out)=={"status","artifact","tokens"}
             and out["status"] in {"valid","invalid","tokenizer_fault"},
             "MEA_VALIDATOR_WORKER_RESPONSE")
    return out


@dataclass(frozen=True, slots=True)
class PinnedValidationHost:
    root: Path
    model_key: str
    # Operator statement about the separate checker's installed program,
    # not a proof that CAPT has inspected that program.
    checker_service_digest: str

    def source_bundle(self,manifest):
        _require(manifest.phase=="P1a" and os.geteuid()!=0,"MEA_VALIDATOR_HOST_PHASE")
        root=self.root
        _require(type(root) is type(Path()) and root.is_absolute(),"MEA_VALIDATOR_PATH")
        try:
            val={n:_root_file(root/folder/n) for folder,n in (
                ("phase0","manhattan_validator.py"),("p1a-parts","p1a_settle.py"),
                ("p1a-parts","public_check_client.py"))}
            verify_validator(manifest,val,checker_service_digest=self.checker_service_digest)
            settings=_root_file(root/"phase0/request-settings.json")
            pins=_root_file(root/"tokenizers/PINS.json")
            module=_root_file(root/"phase0/manhattan_tokens.py")
            _require(self.model_key in {"DSV41F","GLM53F","QW35B"},"MEA_SOURCE_MODEL_KEY")
            entry=_json_object(pins).get(self.model_key,{})
            _require(type(entry) is dict and type(entry.get("files")) is dict,"MEA_SOURCE_TOKENIZER_PINS")
            files={}
            for name in entry["files"]:
                _require(type(name) is str and re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*",name)
                         and not any(part in {".",".."} for part in name.split("/")),
                         "MEA_SOURCE_TOKENIZER_PATH")
                files[name]=_root_file(root/"tokenizers"/self.model_key/name)
            verify_tokenizer(manifest,model_key=self.model_key,settings=settings,pins=pins,
                             tokenizer_module=module,files=files)
        except OSError as exc:
            raise ManifestDenied("MEA_VALIDATOR_SOURCE_UNAVAILABLE") from exc
        return val,settings,module

    def observe(self,manifest,visible):
        val,settings,module=self.source_bundle(manifest)
        return run_verified_worker({"root":str(self.root),"model":self.model_key,"visible":visible,
            "validator":val["manhattan_validator.py"].decode("utf-8"),
            "settle":val["p1a_settle.py"].decode("utf-8"),"tokens":module.decode("utf-8")})


_CHECK_WORKER = r'''
import json,sys,types
job=json.load(sys.stdin)
mod=types.ModuleType("public_check_client")
exec(compile(job["client"],"public_check_client.py","exec"),mod.__dict__)
try:
    report=mod.ask(job["path"],job["uid"],job["invocation"],job["task"],job["artifact"])
except mod.CheckFault as exc:
    out={"report":None,"fault":exc.code if exc.code in mod.STOP or exc.code in {"unreachable","no_reply"} else "bad_reply"}
else:
    out={"report":report,"fault":None}
print(json.dumps(out,ensure_ascii=True))
'''


CHECK_STOP=frozenset({"malformed_request","finalizers_get_no_report","unknown_call","wrong_task",
    "invalid_artifact","not_the_validated_text","call_already_checked","too_large","service_fault",
    "wrong_service","bad_reply"})
CHECK_FAULTS=CHECK_STOP|{"unreachable","no_reply"}


@dataclass(frozen=True, slots=True)
class PinnedCheckerHost:
    """Socket and peer UID are trusted service configuration, not driver data.

    The committed checker hash is an operator statement. Peer credentials
    authenticate the configured account, not the checker executable itself.
    """
    validation: PinnedValidationHost
    socket_path: Path
    service_uid: int

    def ask(self,manifest,invocation_id,task_id,artifact):
        _require(manifest.phase=="P1a" and type(self.validation) is PinnedValidationHost
                 and type(self.service_uid) is int and self.service_uid>0
                 and self.service_uid!=os.geteuid() and os.geteuid()!=0,
                 "MEA_CHECK_HOST_IDENTITY")
        path=self.socket_path
        _require(type(path) is type(Path()) and path.is_absolute() and path==path.resolve(),
                 "MEA_CHECK_SOCKET")
        root=self.validation.root
        try:
            val={n:_root_file(root/folder/n) for folder,n in (
                ("phase0","manhattan_validator.py"),("p1a-parts","p1a_settle.py"),
                ("p1a-parts","public_check_client.py"))}
        except OSError as exc:
            raise ManifestDenied("MEA_CHECK_SOURCE_UNAVAILABLE") from exc
        verify_validator(manifest,val,checker_service_digest=self.validation.checker_service_digest)
        job={"client":val["public_check_client.py"].decode("utf-8"),"path":str(path),
             "uid":self.service_uid,"invocation":invocation_id,"task":task_id,"artifact":artifact}
        try:
            result=subprocess.run([sys.executable,"-I","-B","-c",_CHECK_WORKER],
                input=json.dumps(job,ensure_ascii=True),text=True,encoding="utf-8",
                env={"PATH":os.defpath},cwd="/",capture_output=True,timeout=40,check=False)
        except (OSError,subprocess.TimeoutExpired) as exc:
            raise ManifestDenied("MEA_CHECK_WORKER_UNAVAILABLE") from exc
        _require(result.returncode==0 and len(result.stdout)<=8192,"MEA_CHECK_WORKER_FAILED")
        try:out=json.loads(result.stdout)
        except (ValueError,RecursionError) as exc:raise ManifestDenied("MEA_CHECK_WORKER_RESPONSE") from exc
        _require(type(out) is dict and set(out)=={"report","fault"}
                 and ((type(out["report"]) is str and out["fault"] is None)
                      or (out["report"] is None and out["fault"] in CHECK_FAULTS)),
                 "MEA_CHECK_WORKER_RESPONSE")
        return out
