"""Pass-aware scripted OpenAI-compatible stand-in for a Prompt Intelligence model (capt.passes/1).

NOT a model and NOT evidence of model output quality. It answers CAPT's real
OpenAICompatiblePromptCompilerTransport over loopback HTTP. Responses are
chosen by a scenario marker in the operator prompt and by (stage, step, pass).
Every request and response is logged in full so the harness can prove call
order, what each step consumed, and what the executor finally received.
Execution requests (not compiler payloads) are logged and answered with a
fixed acknowledgement.

Usage: python3 -I provider.py <repo_root> <port_file> <log_jsonl>
"""
from __future__ import annotations

import copy
import hashlib
import json
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

REPO, PORT_FILE, LOG = sys.argv[1], sys.argv[2], sys.argv[3]
sys.path.insert(0, REPO)
from tests.capt_runtime.sdr_fixture import sdr_for_payload  # noqa: E402

MODEL = "scripted-pass-fixture"
_lock = threading.Lock()
FIELDS = ("outcome", "scope", "inputs", "outputs", "constraints", "successCriteria", "ambiguities",
          "assumptions", "blockingQuestions")


def stage(name, **f):
    base = {"stage": name, "outcome": "deliver the requested change", "scope": "the stated request",
            "inputs": [], "outputs": [], "constraints": [], "successCriteria": [], "ambiguities": [],
            "blockingQuestions": [], "assumptions": [], "requestedCapabilities": []}
    base.update(f)
    return base


def find(kind, severity, target, detail, question=""):
    return {"kind": kind, "severity": severity, "target": target, "detail": detail,
            "needsOperator": bool(question), "question": question}


def add(field, text, fid="F-1", note="added"):
    def edit(prev, payload):
        new = copy.deepcopy(prev)
        new[field] = [*new.get(field, []), text]
        return new, [{"findingId": fid, "action": "repaired", "note": note}]
    return edit


def sdr_add_ac(predicate):
    """SIGMA repair: add AC-2 and link it from FR-1 (a real content change)."""
    def edit(prev_doc, payload):
        doc = copy.deepcopy(prev_doc)
        doc["acceptanceCriteria"].append({"id": "AC-2", "predicate": predicate,
                                          "method": "automated test", "threshold": "100% of listed cases"})
        doc["requirements"][0]["criteria"].append("AC-2")
        return doc, [{"findingId": "F-1", "action": "repaired", "note": "added AC-2 for the restart path"}]
    return edit


UNKNOWN = "Should saved notes stay only on this computer, or also sync to your other devices?"
ORDERS_Q = ("When an order is lost, does it vanish after the app restarts, or is it never saved "
            "when the customer pays?")
SCRIPTS = {
    # Q0: normal mode; rough request; material clarification; three intent passes; no engineering.
    "stops losing orders": {
        ("OMNI", "draft", 0): stage("OMNI",
            outcome="Orders placed in the shop app are never lost.",
            scope="the shop's existing order-taking app",
            successCriteria=["An order confirmed to a customer is still listed after the app restarts."],
            assumptions=["'losing orders' means confirmed orders disappear"]),
        ("META", "critique", 1): [find("unknown", "material", "scope",
                                       "the failure point decides what must change", ORDERS_Q)],
        ("OMNI", "repair", 1): add("constraints",
                                   "Save each order when the customer pays, before the confirmation is shown.",
                                   note="applied the user's answer UQ-1-1"),
        ("META", "critique", 2): [find("omission", "minor", "successCriteria",
                                       "no criterion for a double payment")],
        ("OMNI", "repair", 2): add("successCriteria", "Paying twice by accident creates one order, not two."),
    },
    # Q1: ordinary user's raw, incomplete request; consequential unknown; software toggle.
    "remember stuff": {
        "feature": "notes that are still there after the app restarts",
        ("OMNI", "draft", 0): stage("OMNI",
            outcome="Notes the user types are still there after the app is closed and reopened.",
            scope="the user's existing note-taking app",
            successCriteria=["A note typed before closing the app is shown after reopening it."],
            assumptions=["'stuff' means the notes typed into the app"]),
        ("META", "critique", 1): [find("unknown", "material", "scope",
                                       "where notes are stored changes the whole design", UNKNOWN)],
        ("OMNI", "repair", 1): add("constraints", "Notes stay on this computer only; nothing is synced.",
                                   note="applied the user's answer UQ-1-1"),
        ("META", "critique", 2): [find("unknown", "material", "scope", "storage location still open?", UNKNOWN),
                                  find("omission", "minor", "successCriteria", "no criterion for an empty note")],
        ("OMNI", "repair", 2): add("successCriteria", "An empty note is not saved.", fid="F-2"),
        ("FORGE", "draft", 0): stage("FORGE", outcome="Persist notes to a local file on every save; load on start.",
                                     scope="notes storage module of the existing app"),
        ("FORGE", "critique", 1): [find("weak_spot", "minor", "constraints",
                                        "no bound on data loss if the app crashes mid-write")],
        ("FORGE", "repair", 1): add("constraints", "A crash loses at most the note being typed.",
                                    note="added an atomic-write bound"),
        ("SIGMA", "critique", 1): [find("omission", "minor", "acceptanceCriteria",
                                        "no acceptance criterion covers a crash during save")],
        ("SIGMA", "repair", 1): sdr_add_ac("After a forced kill during save, every previously saved note loads"),
    },
    # Q2: conflicting constraints, resolved only by the user.
    "work offline and also sync": {
        ("OMNI", "draft", 0): stage("OMNI", outcome="The app works without internet and syncs to the phone.",
                                    constraints=["Works with no internet connection.", "Syncs to my phone."]),
        ("META", "critique", 1): [find("conflict", "material", "constraints",
                                       "offline-only conflicts with phone sync",
                                       "You asked for no internet and for syncing to your phone. Which should win?")],
        ("OMNI", "repair", 1): lambda prev, pl: (
            {**prev, "constraints": [*prev["constraints"], "Sync runs only when a connection is available."]},
            [{"findingId": "F-1", "action": "repaired", "note": "applied the user's answer UQ-1-1"}]),
    },
    # Q3: precise request; one minimal repair; passes 2-3 find nothing.
    "--verbose to --debug": {
        ("OMNI", "draft", 0): stage("OMNI", outcome="Rename the CLI flag --verbose to --debug.",
                                    scope="tool CLI argument parsing and its test",
                                    successCriteria=["`tool --debug` prints debug logs."]),
        ("META", "critique", 1): [find("omission", "minor", "successCriteria", "old flag behaviour unspecified")],
        ("OMNI", "repair", 1): add("successCriteria", "`tool --verbose` exits with an error that names --debug."),
    },
    # Q4: consequential unknown discovered inside engineering -> blocker, not a question.
    "keep my journal entries": {
        ("OMNI", "draft", 0): stage("OMNI", outcome="Journal entries are saved between app restarts.",
                                    successCriteria=["An entry saved yesterday is listed today."]),
        ("FORGE", "draft", 0): stage("FORGE", outcome="Local storage for journal entries."),
        ("FORGE", "critique", 2): [find("unknown", "material", "data", "retention is a business decision",
                                        "How long must journal entries be kept before they may be deleted?")],
    },
    # Q5: non-sensitive public-code architecture documentation.
    "architecture overview": {
        ("OMNI", "draft", 0): stage("OMNI", outcome="A one-page architecture overview of the public repository.",
                                    outputs=["docs/ARCHITECTURE.md"],
                                    successCriteria=["Every top-level package is described in one sentence."]),
        ("META", "critique", 1): [find("omission", "minor", "successCriteria", "no diagram or data-flow criterion")],
        ("OMNI", "repair", 1): add("successCriteria", "The request path from entry point to storage is described."),
    },
}


def script_for(prompt):
    for marker, script in SCRIPTS.items():
        if marker in prompt:
            return script
    return {}


def respond(payload):
    script = script_for(payload.get("originalPrompt") or "")
    st, step, k = payload["stage"], payload.get("step", "draft"), payload.get("pass", 0)
    ctx = payload.get("stageContext") or {}
    item = script.get((st, step, k))
    if step == "critique":
        found = list(item or [])
        return {"stage": st, "step": "critique", "verdict": "defects_found" if found else "no_defects",
                "findings": found}
    if step == "draft":
        if st == "SIGMA":
            return stage("SIGMA", sdr=sdr_for_payload(payload, feature=script.get("feature", "the requested behaviour")))
        return copy.deepcopy(item) if item else stage(st)
    if step == "repair":
        prev = ctx.get("artifact")
        if st == "SIGMA":
            doc, entries = item(prev, payload) if item else (prev, [])
            return {**stage("SIGMA", sdr=doc), "repairs": entries}
        new, entries = item(prev, payload) if item else (prev, [])
        out = stage(st, **{k2: new[k2] for k2 in FIELDS if k2 in new})
        return {**out, "repairs": entries}
    raise ValueError(step)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, obj, code=200):
        raw = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        if self.path.endswith("/models"):
            return self._send({"data": [{"id": MODEL}]})
        self._send({"error": "not found"}, 404)

    def do_POST(self):
        raw = self.rfile.read(int(self.headers["Content-Length"]))
        body = json.loads(raw)
        msgs = body.get("messages") or []
        payload = None
        try:
            payload = json.loads(msgs[-1]["content"])
            if not isinstance(payload, dict) or "stage" not in payload:
                payload = None
        except Exception:
            payload = None
        if payload is None:
            entry = {"kind": "execution", "messages": msgs, "model": body.get("model"),
                     "bodySha256": hashlib.sha256(raw).hexdigest()}
            out_text = "CAPT_EXEC_RECEIVED"
        else:
            out = respond(payload)
            out_text = json.dumps(out)
            entry = {"kind": "compiler", "stage": payload["stage"], "step": payload.get("step"),
                     "pass": payload.get("pass"), "payload": payload, "response": out,
                     "requestBytes": len(raw), "responseBytes": len(out_text)}
        with _lock, open(LOG, "a") as fh:
            fh.write(json.dumps(entry, sort_keys=True) + "\n")
        self._send({"choices": [{"finish_reason": "stop", "message": {"role": "assistant", "content": out_text}}]})


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
with open(PORT_FILE, "w") as fh:
    fh.write(str(srv.server_address[1]))
srv.serve_forever()
