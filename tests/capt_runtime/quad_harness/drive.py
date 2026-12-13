"""Drive the QUAD-FINAL candidate's real CAPT runtime daemon (capt.passes/1) over its Unix socket.

Every command goes through desktop.capt_runtime_service (RuntimeCommandService,
EventStore, approval and execution authority). The provider is a scripted
loopback stand-in (provider.py), NOT a model.

Usage: python3 -I drive.py <repo_root> <scratch_dir> <out_json>

Isolation: the daemon and this driver use a fresh random at-rest key
(CAPT_STATE_KEY_B64) and a scratch HOME, so neither ever touches the
operator's macOS Keychain or live CAPT state. PYTHONUNBUFFERED is removed so
readiness is proven under a plain shell's buffering.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

REPO, SCRATCH, OUT = Path(sys.argv[1]), Path(sys.argv[2]).resolve(), Path(sys.argv[3])
sys.path.insert(0, str(REPO))
# One ephemeral key for every daemon start and for the offline replay below.
os.environ["CAPT_STATE_KEY_B64"] = base64.b64encode(os.urandom(32)).decode("ascii")
os.environ["HOME"] = str(SCRATCH / "home")
os.environ.pop("PYTHONUNBUFFERED", None)
from desktop.desktop_runtime_client import RuntimeClient  # noqa: E402

PY = sys.executable
MODEL = "scripted-pass-fixture"
STATE = SCRATCH / "state"
LEDGER = STATE / "ledger.db"
SOCK = Path("/tmp/captquad-%d.sock" % os.getpid())
TOKEN = STATE / "token"
PLOG = SCRATCH / "provider-requests.jsonl"
TARGET = SCRATCH / "target-repo"
DEV = "software-development"
EXEC_KINDS = {"driver_run", "tool_execution", "mission", "task"}
HANDOFF_START = "=== CAPT SDR HANDOFF (do not edit) ==="


def canon(obj):
    return hashlib.sha256(json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def plog():
    return [json.loads(x) for x in PLOG.read_text().splitlines()] if PLOG.exists() else []


def start_daemon(name):
    env = dict(os.environ, NO_PROXY="127.0.0.1,localhost", no_proxy="127.0.0.1,localhost",
               PYTHONDONTWRITEBYTECODE="1")
    env.pop("PYTHONUNBUFFERED", None)
    log = open(SCRATCH / name, "w")
    proc = subprocess.Popen([PY, "-m", "desktop.capt_runtime_service", "--ledger", str(LEDGER),
                             "--sock", str(SOCK), "--token-file", str(TOKEN)],
                            cwd=str(REPO), env=env, stdout=log, stderr=subprocess.STDOUT)
    deadline = time.time() + 60
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit("daemon exited early rc=%s" % proc.returncode)
        if "CAPT_RUNTIME_SERVICE_READY" in (SCRATCH / name).read_text():
            c = RuntimeClient(str(SOCK), str(TOKEN), command_timeout=180)
            c.connect()
            return proc, c
        time.sleep(0.2)
    proc.kill()
    raise SystemExit("daemon not ready after 60s; log tail: " + (SCRATCH / name).read_text()[-1500:])


def stop_daemon(proc, c):
    c.disconnect()
    proc.send_signal(signal.SIGTERM)
    try:
        return proc.wait(timeout=30)
    except subprocess.TimeoutExpired:
        proc.kill()
        return "killed"


class Run:
    def __init__(self, report):
        self.report = report
        self.c = None
        self.case = None

    def cmd(self, op, payload, idem, expect=None):
        before = len(plog())
        t0 = time.monotonic()
        r = self.c.command(op, payload, idem)
        ms = int((time.monotonic() - t0) * 1000)
        calls = plog()[before:]
        res = r.get("result") or {}
        step = {"op": op, "idempotencyKey": idem, "receiptStatus": r.get("status"),
                "detail": r.get("detail"), "elapsedMs": ms,
                "providerCalls": [(x.get("stage"), x.get("step"), x.get("pass")) if x["kind"] == "compiler"
                                  else ("EXECUTION",) for x in calls],
                "compilationStatus": res.get("status") if "proposalId" in res else None,
                "revision": res.get("revision"), "blockingQuestions": res.get("blockingQuestions")}
        self.report["cases"][self.case]["steps"].append(step)
        if expect is not None:
            ok = (r.get("status") == expect[0]) and (len(expect) < 2 or expect[1] in json.dumps(r))
            step["expectation"] = {"expected": list(expect), "met": ok}
            if not ok:
                self.report["unmetExpectations"].append({"case": self.case, "op": op, "idem": idem,
                                                         "receipt": {k: r.get(k) for k in ("status", "detail")}})
        return r

    def check(self, name, ok, detail=None):
        entry = {"case": self.case, "check": name, "ok": bool(ok)}
        if detail is not None:
            entry["detail"] = detail
        self.report["checks"].append(entry)
        if not ok:
            self.report["unmetExpectations"].append(entry)
        return ok

    def calls_by_stage(self):
        out = {}
        for step in self.report["cases"][self.case]["steps"]:
            for c in step["providerCalls"]:
                out[c[0]] = out.get(c[0], 0) + 1
        return out

    def begin(self, name, prompt, mode):
        self.case = name
        self.report["cases"][name] = {"prompt": prompt, "mode": mode, "steps": []}

    def finish(self, pid):
        st = self.c.get_state("prompt_proposal-" + pid)
        case = self.report["cases"][self.case]
        case["proposalId"] = pid
        case["final"] = st
        case["finalSha256"] = canon(st)
        case["streamEvents"] = [e.get("eventType") or (e.get("payload") or {}).get("eventType")
                                for e in self.c.get_stream_events("prompt_proposal-" + pid)]
        return st


def main():
    SCRATCH.mkdir(parents=True, exist_ok=False)
    (SCRATCH / "home").mkdir()
    STATE.mkdir()
    TARGET.mkdir()
    (TARGET / "README.md").write_text("A small notes app.\n")
    (TARGET / "notes.py").write_text("NOTES = []\n\ndef add(text):\n    NOTES.append(text)\n")
    port_file = SCRATCH / "provider.port"
    prov = subprocess.Popen([PY, "-I", str(Path(__file__).parent / "provider.py"), str(REPO), str(port_file), str(PLOG)])
    for _ in range(200):
        if port_file.exists() and port_file.read_text():
            break
        time.sleep(0.05)
    port = int(port_file.read_text())
    ui = STATE / "ui"
    ui.mkdir()
    (ui / "providers.json").write_text(json.dumps({"providers": [{
        "id": "scripted", "kind": "local", "transport": "openai_compatible",
        "base_url": "http://127.0.0.1:%d/v1" % port, "enabled": True, "models": [MODEL]}]}))
    (ui / "models.json").write_text(json.dumps({"default": {"provider": "scripted", "model": MODEL}}))

    report = {"repoHead": subprocess.check_output(["git", "-C", str(REPO), "rev-parse", "HEAD"]).decode().strip(),
              "repoDirty": subprocess.check_output(["git", "-C", str(REPO), "status", "--porcelain"]).decode(),
              "cases": {}, "unmetExpectations": [], "checks": [], "restarts": []}
    R = Run(report)

    def compile_(prompt, mode, idem):
        return R.cmd("compile_prompt_proposal", {
            "originalPrompt": prompt, "targetRoot": str(TARGET), "promptIntelligence": "AUTO", "mode": mode,
            "provider": "scripted", "model": MODEL, "requestedContextBudget": 32000,
            "requestedCapabilities": []}, idem, ("accepted",))["result"]

    def ref(p):
        return {"proposalId": p["proposalId"], "proposalRevision": p["revision"]}

    try:
        dA, R.c = start_daemon("daemon-A.log")
        caps = json.dumps(R.c.capabilities())
        report["capabilitiesAdvertiseNewOps"] = all(op in caps for op in (
            "answer_prompt_proposal_questions", "resume_prompt_proposal_compilation",
            "enable_prompt_proposal_software_development"))

        # ---- Q0: NORMAL mode, rough request with a material clarification (daemon A) ----
        q0 = "my shop app stops losing orders sometimes can u fix"
        R.begin("Q0-normal-clarification", q0, "normal")
        p = compile_(q0, "normal", "q0-compile")
        R.check("asks the material question and stops", p["status"] == "clarification_required"
                and [q["id"] for q in p["compilerSession"]["questions"] if q.get("status") == "open"] == ["UQ-1-1"],
                p["status"])
        R.check("question halts before pass 1 repair", p["compilerSession"]["intent"]["passesCompleted"] == 0)
        q0_pid = p["proposalId"]

        # ---- Q1: acceptance flow, part 1 (daemon A) ----
        q1 = "make my app remember stuff after i close it"
        R.begin("Q1-acceptance-raw-incomplete-request", q1, DEV)
        p = compile_(q1, DEV, "q1-compile")
        R.cmd("enable_prompt_proposal_software_development", ref(p), "q1-early-toggle",
              ("rejected", "SOFTWARE_TOGGLE_BEFORE_INTENT_PASS_3"))
        R.cmd("compile_prompt_proposal", {
            "originalPrompt": q1, "targetRoot": str(TARGET), "promptIntelligence": "AUTO", "mode": DEV,
            "provider": "scripted", "model": MODEL, "requestedContextBudget": 32000,
            "requestedCapabilities": []}, "q1-compile", ("idempotent",))
        q1_pid = p["proposalId"]
        report["restarts"].append({"after": "Q1 clarification", "daemonA_exit": stop_daemon(dA, R.c)})

        # ---- restart (daemon B) ----
        dB, R.c = start_daemon("daemon-B.log")

        # ---- Q0 continued after restart ----
        R.case = "Q0-normal-clarification"
        p = R.c.get_state("prompt_proposal-" + q0_pid)
        R.check("question restored after restart, same id",
                [q["id"] for q in p["compilerSession"]["questions"] if q.get("status") == "open"] == ["UQ-1-1"])
        R.cmd("enable_prompt_proposal_software_development", ref(p), "q0-toggle-normal",
              ("rejected", "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE"))
        R.cmd("resume_prompt_proposal_compilation", ref(p), "q0-resume-unanswered",
              ("rejected", "AWAITING_OPERATOR_ANSWERS"))
        q0_answer = "They vanish after the app restarts; the customer had already paid."
        p = R.cmd("answer_prompt_proposal_questions", {**ref(p), "answers": [
            {"questionId": "UQ-1-1", "answer": q0_answer}]}, "q0-answer", ("accepted", "ready_for_approval"))["result"]
        R.cmd("answer_prompt_proposal_questions", {**ref(p), "answers": [
            {"questionId": "UQ-1-1", "answer": q0_answer}]}, "q0-answer-again", ("rejected",))
        sess = p["compilerSession"]
        R.check("exactly three intent passes", sess["intent"]["passesCompleted"] == 3
                and sorted({e["passNo"] for e in sess["lineage"] if e.get("stage") == "META"}) == [1, 2, 3],
                sess["intent"]["passesCompleted"])
        R.check("phase intent_complete, software not enabled",
                sess["phase"] == "intent_complete" and not sess["software"]["enabled"], sess["phase"])
        cbs = R.calls_by_stage()
        R.check("zero FORGE/SIGMA calls", not cbs.get("FORGE") and not cbs.get("SIGMA"), cbs)
        pp = p["proposedPrompt"]
        R.check("rewritten prompt carries the answer and both repairs",
                q0_answer in pp and "before the confirmation is shown" in pp and "one order, not two" in pp)
        R.check("answer provenance is human", all(a.get("actorKind") == "human" for a in sess["answers"]),
                sess["answers"])
        R.cmd("enable_prompt_proposal_software_development", ref(p), "q0-toggle-after-pass-3",
              ("rejected", "SOFTWARE_TOGGLE_NOT_SOFTWARE_MODE"))
        R.check("refused pivot recorded nothing",
                R.c.get_state("prompt_proposal-" + q0_pid)["revision"] == p["revision"])
        report["cases"][R.case]["rewrittenPrompt"] = pp
        R.finish(q0_pid)
        R.case = "Q1-acceptance-raw-incomplete-request"

        p = R.c.get_state("prompt_proposal-" + q1_pid)
        report["cases"][R.case]["afterRestart"] = {
            "compilationStatus": p["compilationStatus"], "openQuestions": p["blockingQuestions"],
            "pendingPass": (p["compilerSession"].get("pending") or {}).get("pass"),
            "piRequestStatus": (R.c._query({"op": "pi_request_status", "proposalId": q1_pid}).get("result") or {}).get("status")}
        R.cmd("resume_prompt_proposal_compilation", ref(p), "q1-resume-unanswered",
              ("rejected", "AWAITING_OPERATOR_ANSWERS"))
        R.cmd("answer_prompt_proposal_questions", {**ref(p), "answers": [
            {"questionId": "uq-1-1", "answer": "Only this computer."}]}, "q1-answer-wrong-case",
              ("rejected", "ANSWER_UNKNOWN_QUESTION"))
        p = R.cmd("answer_prompt_proposal_questions", {**ref(p), "answers": [
            {"questionId": "UQ-1-1", "answer": "Only this computer. Nothing should sync."}]}, "q1-answer",
            ("accepted", "awaiting_software_toggle"))["result"]
        R.cmd("request_prompt_proposal_approval", {**ref(p), "selection": "upgrade"}, "q1-approve-too-early",
              ("rejected", "NOT_ELIGIBLE_FOR_UPGRADE"))
        p = R.cmd("enable_prompt_proposal_software_development", ref(p), "q1-toggle",
                  ("accepted", "ready_for_approval"))["result"]
        sess = p["compilerSession"]
        R.check("three autonomous FORGE and SIGMA passes", sess["forge"]["passesCompleted"] == 3
                and sess["sigma"]["passesCompleted"] == 3, (sess["forge"]["passesCompleted"], sess["sigma"]["passesCompleted"]))
        R.check("no question asked during engineering",
                all(q["pass"] <= 3 and q["id"].startswith("UQ-") for q in sess["questions"]) and len(sess["questions"]) == 1,
                [q["id"] for q in sess["questions"]])
        R.check("populated SDR with digest", p["artifact"]["status"] in ("admitted", "populated", "ready")
                or p["artifact"].get("documentDigest", "").startswith("sha256:"), p["artifact"].get("status"))
        R.cmd("enable_prompt_proposal_software_development", ref(p), "q1-toggle-again",
              ("rejected", "SOFTWARE_ALREADY_ENABLED"))
        ap = R.cmd("request_prompt_proposal_approval", {**ref(p), "selection": "upgrade", "responseMode": "SPOCK",
                                                       "humanVerificationRequired": True,
                                                       "expiresAt": "2030-01-01T00:00:00Z"},
                   "q1-approve", ("accepted",))["result"]
        appr = R.c.get_state("human_approval-" + ap["requestId"])
        report["cases"][R.case]["approvalBinding"] = appr["scope"]["approvalBinding"]
        R.check("approval binds the exact SDR digest",
                json.dumps(appr["scope"]["approvalBinding"]).count(p["artifact"]["documentDigest"]) >= 1)
        R.cmd("submit_approval_decision", {"requestId": ap["requestId"], "decision": "approve"},
              "q1-decide", ("accepted",))
        run = {"targetRoot": str(TARGET), "provider": "scripted", "model": MODEL,
               "requestedContextBudget": 32000, "approvalRequestId": ap["requestId"],
               "missionId": ap.get("missionId"), "taskId": ap.get("taskId"), "driverRunId": ap.get("driverRunId"),
               "responseMode": "SPOCK", "humanVerificationRequired": True}
        art = p["artifact"]
        handoff = p["proposedPrompt"][p["proposedPrompt"].index(HANDOFF_START):]
        stripped = p["proposedPrompt"].replace("\n\n" + handoff, "")
        other = p["proposedPrompt"].replace(art["documentDigest"], "sha256:" + "0" * 64)
        R.cmd("run_approved_hermes_inspection", {**run, "objective": stripped}, "q1-exec-handoff-stripped",
              ("rejected", "AT_EXECUTION"))
        R.cmd("run_approved_hermes_inspection", {**run, "objective": other}, "q1-exec-digest-substituted",
              ("rejected", "AT_EXECUTION"))
        report["cases"][R.case]["approvalAfterRejectedRuns"] = {
            k: R.c.get_state("human_approval-" + ap["requestId"]).get(k) for k in ("state", "remainingUses")}
        ex = R.cmd("run_approved_hermes_inspection", {**run, "objective": p["proposedPrompt"]}, "q1-exec",
                   ("accepted",))
        execs = [x for x in plog() if x["kind"] == "execution"]
        sent = "\n".join(m.get("content", "") for m in (execs[-1]["messages"] if execs else []))
        doc = art["document"]
        report["cases"][R.case]["executorReceived"] = {
            "executionRequests": len(execs),
            "handoffBlockVerbatim": handoff in sent,
            "sdrDigestPresent": art["documentDigest"] in sent,
            "requirementIdsPresent": {r["id"]: (r["id"] in sent and r["statement"] in sent) for r in doc["requirements"]},
            "acceptanceIdsPresent": {a["id"]: (a["id"] in sent and a["predicate"] in sent) for a in doc["acceptanceCriteria"]},
            "operatorAnswerPresent": "Only this computer. Nothing should sync." in sent,
            "executionReceiptStatus": ex.get("status"),
            "executionResultKeys": sorted((ex.get("result") or {}).keys()),
            "dispatchPromptSha256": hashlib.sha256(sent.encode()).hexdigest(),
        }
        (SCRATCH / "executor-received-Q1.txt").write_text(sent)
        er = report["cases"][R.case]["executorReceived"]
        R.check("executor got the handoff verbatim with every FR/AC and the digest",
                er["executionRequests"] == 1 and er["handoffBlockVerbatim"] and er["sdrDigestPresent"]
                and all(er["requirementIdsPresent"].values()) and all(er["acceptanceIdsPresent"].values()))
        R.finish(q1_pid)

        # ---- Q2: conflicting constraints ----
        q2 = "my app should work offline and also sync to my phone"
        R.begin("Q2-conflicting-constraints", q2, "normal")
        p = compile_(q2, "normal", "q2-compile")
        R.cmd("answer_prompt_proposal_questions", {**ref(p), "answers": [
            {"questionId": "UQ-1-1", "answer": "Offline first. Sync only when there is a connection."}]},
            "q2-answer-incomplete-dup", None)
        R.finish(p["proposalId"])

        # ---- Q3: precise request, minimal repair ----
        q3 = "Rename the CLI flag --verbose to --debug and update its test."
        R.begin("Q3-precise-minimal-repair", q3, "normal")
        p = compile_(q3, "normal", "q3-compile")
        R.finish(p["proposalId"])

        # ---- Q4: consequential unknown inside engineering ----
        q4 = "i want the app to keep my journal entries"
        R.begin("Q4-engineering-consequential-unknown", q4, DEV)
        p = compile_(q4, DEV, "q4-compile")
        p = R.cmd("enable_prompt_proposal_software_development", ref(p), "q4-toggle", ("accepted", "blocked"))["result"]
        R.cmd("request_prompt_proposal_approval", {**ref(p), "selection": "upgrade"}, "q4-approve",
              ("rejected", "NOT_ELIGIBLE_FOR_UPGRADE"))
        R.finish(p["proposalId"])

        # ---- Q5: public-code architecture documentation ----
        q5 = "write an architecture overview doc for this open source repo"
        R.begin("Q5-public-architecture-doc", q5, "normal")
        p = compile_(q5, "normal", "q5-compile")
        R.cmd("enable_prompt_proposal_software_development", ref(p), "q5-toggle-unrequested", None)
        R.finish(p["proposalId"])

        # ---- Q6: software mode with an alias (symlink) target root ----
        q6 = "make my app remember stuff after i close it (alias root)"
        R.begin("Q6-alias-target-root", q6, DEV)
        alias = SCRATCH / "alias-target"
        alias.symlink_to(TARGET, target_is_directory=True)
        R.cmd("compile_prompt_proposal", {
            "originalPrompt": q6, "targetRoot": str(alias), "promptIntelligence": "AUTO", "mode": DEV,
            "provider": "scripted", "model": MODEL, "requestedContextBudget": 32000, "requestedCapabilities": []},
            "q6-compile", ("rejected", "PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL"))
        R.check("alias root refused before any compiler call", R.calls_by_stage() == {}, R.calls_by_stage())
        report["cases"][R.case]["proposalId"] = None

        report["kindsAfter"] = sorted({(i.get("kind") if isinstance(i, dict) else i[1]) for i in R.c.list_aggregates()})
        report["restarts"].append({"after": "all cases", "daemonB_exit": stop_daemon(dB, R.c)})

        # ---- daemon C: read-back after a second restart ----
        before = len(plog())
        dC, c = start_daemon("daemon-C.log")
        report["readBackAfterRestart"] = {}
        for name, case in report["cases"].items():
            if not case.get("proposalId"):
                continue
            st = c.get_state("prompt_proposal-" + case["proposalId"])
            pi = c._query({"op": "pi_request_status", "proposalId": case["proposalId"]}).get("result") or {}
            report["readBackAfterRestart"][name] = {"equal": canon(st) == case["finalSha256"],
                                                    "piRequestStatus": pi.get("status")}
        report["providerCallsDuringReadBack"] = len(plog()) - before
        stop_daemon(dC, c)

        from capt_runtime.store import EventStore
        from capt_runtime.replay import full_replay
        store = EventStore(str(LEDGER))
        replay = full_replay(store)
        report["offlineReplay"] = {name: replay.aggregates["prompt_proposal-" + case["proposalId"]]
                                   == store.require_state("prompt_proposal-" + case["proposalId"])
                                   for name, case in report["cases"].items() if case.get("proposalId")}
        store.close()
    finally:
        prov.terminate()
        prov.wait(timeout=10)
        if SOCK.exists():
            SOCK.unlink()
    report["providerRequestsTotal"] = len(plog())
    OUT.write_text(json.dumps(report, indent=2, sort_keys=True))
    print("wrote", OUT, "unmet:", len(report["unmetExpectations"]))


main()
