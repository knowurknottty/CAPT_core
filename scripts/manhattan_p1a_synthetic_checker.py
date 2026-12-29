#!/usr/bin/env python3
"""Independent synthetic-only public checker for isolated P1a qualification.

No study data. This is a real, bounded AF_UNIX service for the fixed invented
task, not the production checker. The operator must supply a separately
authorized non-root service UID and existing dedicated socket/database path.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import socket
import sqlite3
import stat
import struct
import subprocess
import sys

TASK_ID="qualification-task"
TASK="SYNTHETIC QUALIFICATION ONLY. For k=1 through 8, compute S_k=3*k+1. Return the eight integers and notes."
SLOTS=tuple(f"S{i}" for i in range(1,9))
COVERED=("S1","S3","S6","S8")
WORK=frozenset(f"c{i}" for i in range(1,9))
FINAL="c9"
BOUND=256*1024


def unique_pairs(pairs):
    obj=dict(pairs)
    if len(obj)!=len(pairs):raise ValueError("duplicate key")
    return obj


def invalid(_):
    raise ValueError("not an integer")


def artifact_values(text):
    if type(text) is not str or not text or len(text)>24000:raise ValueError("artifact size")
    obj=json.loads(text,object_pairs_hook=unique_pairs,parse_float=invalid,parse_constant=invalid)
    if type(obj) is not dict or set(obj)!={"answers","notes"} or type(obj["notes"]) is not str:
        raise ValueError("artifact fields")
    answers=obj["answers"]
    if type(answers) is not dict or set(answers)!=set(SLOTS):raise ValueError("slots")
    if any(v is not None and (type(v) is not int or len(str(abs(v)))>18) for v in answers.values()):
        raise ValueError("integer")
    canonical=json.dumps({"answers":{s:answers[s] for s in SLOTS},"notes":obj["notes"]},
                         ensure_ascii=False,separators=(", ",": "))
    canonical.encode("utf-8")
    if text!=canonical:raise ValueError("not canonical")
    return answers


def initialize(db):
    db.execute("CREATE TABLE IF NOT EXISTS checked(invocation TEXT PRIMARY KEY, artifact TEXT NOT NULL, report TEXT NOT NULL)")
    db.commit()


def error(code):return {"ok":False,"error":code}


def check_request(db,raw):
    """Exact protocol semantics and durable one-report-per-invocation identity."""
    if not raw or len(raw)>BOUND:return error("too_large")
    try:q=json.loads(raw,object_pairs_hook=unique_pairs,parse_constant=invalid)
    except (ValueError,UnicodeError,RecursionError):return error("malformed_request")
    if type(q) is not dict or set(q)!={"invocation_id","task_id","artifact"} or any(type(v) is not str for v in q.values()):
        return error("malformed_request")
    inv=q["invocation_id"]
    if inv==FINAL:return error("finalizers_get_no_report")
    if inv not in WORK:return error("unknown_call")
    if q["task_id"]!=TASK_ID:return error("wrong_task")
    text=q["artifact"]
    try:answers=artifact_values(text)
    except (ValueError,UnicodeError,RecursionError):
        return error("not_the_validated_text")
    report="Public check: "+"; ".join(f"{s} "+("blank" if answers[s] is None else "pass" if answers[s]==3*int(s[1:])+1 else "fail") for s in COVERED)+". Other slots are not checked."
    fingerprint=hashlib.sha256(text.encode()).hexdigest()
    with db:
        prior=db.execute("SELECT artifact,report FROM checked WHERE invocation=?",(inv,)).fetchone()
        if prior is not None:
            if prior[0]!=text:return error("call_already_checked")
            report=prior[1]
        else:db.execute("INSERT INTO checked VALUES(?,?,?)",(inv,text,report))
    return {"ok":True,"invocation_id":inv,"artifact_sha256":fingerprint,"report":report}


def offline_namespace():
    """Check runtime namespace, not /sys's potentially stale mount view."""
    if not sys.platform.startswith("linux"):raise RuntimeError("Linux isolation required")
    result=subprocess.run(["ip","-o","link","show"],capture_output=True,text=True,timeout=5,check=True)
    lines=result.stdout.splitlines()
    if len(lines)!=1 or lines[0].split(": ",2)[1]!="lo":
        raise RuntimeError("only loopback interface may exist")
    return os.readlink("/proc/self/ns/net")


def check_paths(path,db_path):
    """Require checker-controlled, non-replaceable paths before opening them.

    Shared group traversal and socket access are allowed; write access to the
    directory would let the execution account unlink the checker database.
    A writable or execution-owned ancestor could replace the entire directory.
    """
    uid=os.geteuid()
    if (not path.is_absolute() or path!=path.resolve() or path.exists()
            or not db_path.is_absolute() or db_path!=db_path.resolve() or path.parent!=db_path.parent
            or path==db_path or not path.parent.is_dir() or path.parent.stat().st_uid!=uid
            or path.parent.stat().st_mode&0o022):
        raise SystemExit("REFUSED: existing dedicated checker-owned directory required")
    if db_path.exists() and (not db_path.is_file() or db_path.stat().st_uid!=uid or db_path.stat().st_mode&0o077):
        raise SystemExit("REFUSED: database custody")
    for ancestor in path.parent.parents:
        info=ancestor.lstat()
        if info.st_uid not in {0,uid} or info.st_mode&0o022 or not stat.S_ISDIR(info.st_mode):
            raise SystemExit("REFUSED: checker path ancestor custody")


def serve(path,db_path,client_uid,max_requests):
    if not sys.platform.startswith("linux") or os.geteuid()==0 or client_uid<=0 or client_uid==os.geteuid():
        raise SystemExit("REFUSED: Linux distinct non-root UIDs required")
    namespace=offline_namespace()
    if not 1<=max_requests<=64:raise SystemExit("REFUSED: request bound")
    check_paths(path,db_path)
    os.umask(0o077)
    with sqlite3.connect(db_path) as db,socket.socket(socket.AF_UNIX,socket.SOCK_STREAM) as listener:
        initialize(db)
        listener.bind(str(path));os.chmod(path,0o660);listener.listen(4);listener.settimeout(180)
        try:
            print(json.dumps({"kind":"synthetic_checker_ready","uid":os.geteuid(),"clientUid":client_uid,
                "scriptSha256":hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),"socket":str(path),"networkNamespace":namespace,
                "initialReports":db.execute("SELECT count(*) FROM checked").fetchone()[0]}),flush=True)
            for _ in range(max_requests):
                conn,_=listener.accept()
                with conn:
                    conn.settimeout(5)
                    _,peer_uid,_=struct.unpack("3i",conn.getsockopt(socket.SOL_SOCKET,socket.SO_PEERCRED,12))
                    if peer_uid!=client_uid:continue
                    raw=bytearray()
                    try:
                        while not raw.endswith(b"\n") and len(raw)<=BOUND:
                            block=conn.recv(min(4096,BOUND+1-len(raw)))
                            if not block:break
                            raw.extend(block)
                        out=check_request(db,bytes(raw)) if raw.endswith(b"\n") else error("too_large" if len(raw)>BOUND else "malformed_request")
                        conn.sendall(json.dumps(out).encode()+b"\n")
                    except (OSError,sqlite3.Error):
                        try:conn.sendall(json.dumps(error("service_fault")).encode()+b"\n")
                        except OSError:pass
            print(json.dumps({"kind":"synthetic_checker_summary","uniqueReports":db.execute("SELECT count(*) FROM checked").fetchone()[0]}),flush=True)
        finally:path.unlink()


def main():
    p=argparse.ArgumentParser(description=__doc__)
    p.add_argument("--socket",type=Path,required=True);p.add_argument("--database",type=Path,required=True)
    p.add_argument("--client-uid",type=int,required=True);p.add_argument("--max-requests",type=int,default=10)
    a=p.parse_args();serve(a.socket,a.database,a.client_uid,a.max_requests)


if __name__=="__main__":main()
