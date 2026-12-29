"""Protocol-only tests for the synthetic checker; not distinct-UID qualification."""
import json
import sqlite3
from contextlib import closing
import pytest
from scripts.manhattan_p1a_synthetic_checker import check_request,check_paths,initialize,TASK_ID,SLOTS
from capt_runtime.manifest_phase_settlement import canonical_artifact

VISIBLE=json.dumps({"answers":{s:(None if s=="S3" else 0 if s=="S6" else 3*int(s[1:])+1) for s in SLOTS},
                    "notes":"synthetic café"},ensure_ascii=False)
ART=canonical_artifact(VISIBLE)
REPORT="Public check: S1 pass; S3 blank; S6 fail; S8 pass. Other slots are not checked."

def request(**extra):
    return json.dumps({"invocation_id":"c1","task_id":TASK_ID,"artifact":ART}|extra).encode()

def test_synthetic_checker_persists_exact_report(tmp_path):
    path=tmp_path/"checker.sqlite"
    with closing(sqlite3.connect(path)) as db:
        initialize(db)
        got=check_request(db,request())
        assert got["ok"] is True and got["report"]==REPORT
    with closing(sqlite3.connect(path)) as db:
        initialize(db)
        assert check_request(db,request())==got
        assert check_request(db,request(artifact=ART.replace("café","changed")))["error"]=="call_already_checked"
        assert db.execute("SELECT count(*) FROM checked").fetchone()==(1,)

@pytest.mark.parametrize("raw,reason",[
    (b'{}',"malformed_request"),
    (b'{"invocation_id":"c1","invocation_id":"c2"}',"malformed_request"),
    (request(invocation_id="c9"),"finalizers_get_no_report"),
    (request(invocation_id="unknown"),"unknown_call"),
    (request(task_id="wrong"),"wrong_task"),
    (request(artifact=" "+VISIBLE),"not_the_validated_text"),
    (request(artifact=ART.replace('"S1": 4','"S1": true')),"not_the_validated_text"),
    (request(artifact=ART.replace('"S1": 4','"S1": 4.0')),"not_the_validated_text"),
    (b"x"*(256*1024+1),"too_large"),
])
def test_synthetic_checker_refuses_without_record(raw,reason):
    with closing(sqlite3.connect(":memory:")) as db:
        initialize(db)
        assert check_request(db,raw)=={"ok":False,"error":reason}
        assert db.execute("SELECT count(*) FROM checked").fetchone()==(0,)

@pytest.mark.parametrize("mode",[0o770,0o707])
def test_checker_refuses_writable_directory(tmp_path,mode):
    directory=tmp_path/"checker"
    directory.mkdir()
    directory.chmod(mode)
    with pytest.raises(SystemExit,match="dedicated checker-owned directory"):
        check_paths(directory/"socket",directory/"checker.sqlite")
    assert not (directory/"socket").exists() and not (directory/"checker.sqlite").exists()


def test_checker_refuses_writable_ancestor(tmp_path):
    ancestor=tmp_path/"shared"
    ancestor.mkdir()
    ancestor.chmod(0o770)
    directory=ancestor/"checker"
    directory.mkdir(mode=0o750)
    with pytest.raises(SystemExit,match="path ancestor custody"):
        check_paths(directory/"socket",directory/"checker.sqlite")
    assert not (directory/"socket").exists() and not (directory/"checker.sqlite").exists()


def test_checker_refuses_nonprivate_existing_database(tmp_path):
    directory=tmp_path/"checker"
    directory.mkdir(mode=0o750)
    db=directory/"checker.sqlite"
    db.write_bytes(b"synthetic")
    db.chmod(0o640)
    with pytest.raises(SystemExit,match="database custody"):
        check_paths(directory/"socket",db)
    assert db.read_bytes()==b"synthetic"
