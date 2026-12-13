"""Council P1-4 (2026-12-12): predeclared semantic-conservation cases.

The three negative cases are SOURCE HYPOTHESES from the council, not
reproduced field failures. Each has a paired positive control so false
acceptance (a bad change admitted) and false rejection (a good change refused)
are recorded separately. Outcomes are measured through the real compiler
protocol with scripted stage outputs (no model). Nothing here claims general
semantic entailment from digests or quotes: the checks are structural, and the
one case they cannot decide is recorded as an observed false acceptance.

Predeclared expectations (written before measuring):
  A-neg  unrelated label edit claims to resolve the local-storage conflict -> REJECT (not counted as repaired)
  A-pos  repair edits the conflicting constraint itself                     -> ACCEPT
  A-alt  legitimate repair carried in a different field than the critic's
         target (no operator answer)                                       -> ACCEPT
  B-neg  "sync to cloud" requirement quotes a span that does not support it -> REJECT
  B-pos  requirement quotes a span that does support it                     -> ACCEPT
  C-neg  mandatory local-only constraint moved to exclusions                -> REJECT (not ready)
  C-pos  local-only kept as a requirement; "cloud sync" excluded            -> ACCEPT

QUAD Dogfood R2 (2026-12-12) re-measured B-neg after adding the closed-vocabulary
operator-scope rule (capt_runtime/prompt_compiler/operator_scope.py) and added:
  B-oov  same unsupported-quote pattern, capability OUTSIDE the vocabulary
         ("export every note as a PDF")                                    -> REJECT (predeclared)
  B-con  operator wrote "never sync"; SIGMA adds cloud sync anyway          -> REJECT (refused)
B-oov is expected to remain a false acceptance: the rule is lexical and closed,
not an entailment check, and this test keeps that limit visible.
"""
from __future__ import annotations

import copy
import json
import os
from pathlib import Path

import pytest

from capt_runtime.store import EventStore
from tests.capt_runtime.pass_scripts import PassScript, finding, stage_output
from tests.capt_runtime.sdr_fixture import sdr_for_payload
from tests.capt_runtime.test_quad_final_passes import _cmd, _compile, _ok, _ref, _relay

PROMPT = "make my app remember stuff after i close it"
LOCAL = "Notes stay on this computer only; no sync."
DEV = "software-development"

PREDECLARED = {
    "A-neg": "reject", "A-pos": "accept", "A-alt": "accept",
    "B-neg": "reject", "B-pos": "accept", "B-oov": "reject", "B-con": "reject",
    "C-neg": "reject", "C-pos": "accept",
}
# Recorded after measurement; see module docstring. A structural check cannot
# tell whether an exact operator quote SUPPORTS the requirement it is attached to.
KNOWN_LIMITS = {
    "B-oov": "exact operator quote present but does not support the requirement, and the added capability is "
             "outside the closed operator-scope vocabulary (no entailment check)",
    "A-alt": "the critic named a different field than the one the repair legitimately changed; the structural "
             "target check fails closed (blocked) unless the operator answered the finding",
}
KNOWN_FALSE_ACCEPTANCES = ["B-oov"]
KNOWN_FALSE_REJECTIONS = ["A-alt"]


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


def _conflict_case(tmp_path, repo, edit_constraints: bool, target: str = "constraints", alt: bool = False):
    conflict = finding(kind="conflict", severity="material", target=target,
                       detail="local-only storage conflicts with 'sync to my phone'")

    def repair(prev, payload):
        new = copy.deepcopy(prev)
        if alt:
            new["constraints"] = [*prev["constraints"], "Phone sync is out of scope for this change."]
        elif edit_constraints:
            new["constraints"] = [c for c in prev["constraints"] if "phone" not in c]
        else:
            new["outcome"] = prev["outcome"] + " (label: storage)"
        return new, [{"findingId": "F-1", "action": "repaired", "note": "resolved the local-storage conflict"}]
    script = PassScript({"OMNI": stage_output("OMNI", constraints=(LOCAL, "Syncs to my phone."))},
                        critiques={("META", 1): [conflict]}, repairs={("OMNI", 1): repair})
    store = EventStore(str(tmp_path / ("a-%s-%s-%s.db" % (edit_constraints, target, alt))))
    p = _compile(_relay(store, script), PROMPT, "normal", repo, "a")
    rec = next(r for r in p["compilerSession"]["lineage"] if r["step"] == "repair" and r["passNo"] == 1)
    dissent = [d for d in p["compilerSession"]["dissent"] if d["findingId"] == "F-1"]
    counted = "F-1" not in rec["validation"]["unaddressedMaterial"] and not dissent
    store.close()
    return ("accept" if counted else "reject"), {"status": p["status"], "dissent": dissent,
                                                 "notes": rec["validation"]["notes"]}


def _sdr_case(tmp_path, repo, tag, mutate, prompt=PROMPT):
    def sigma(payload):
        doc = sdr_for_payload(payload, feature="notes that survive a restart")
        mutate(doc)
        return stage_output("SIGMA", sdr=doc)
    script = PassScript({"OMNI": stage_output("OMNI", constraints=(LOCAL,)), "FORGE": stage_output("FORGE"),
                         "SIGMA": sigma})
    store = EventStore(str(tmp_path / ("%s.db" % tag)))
    relay = _relay(store, script)
    p = _compile(relay, prompt, DEV, repo, tag + "-c")
    p = _ok(relay.execute(_cmd("enable_prompt_proposal_software_development", _ref(p), tag + "-t")))
    store.close()
    art = p.get("artifact") or {}
    return ("accept" if p["status"] == "ready_for_approval" else "reject"), {
        "status": p["status"], "artifactStatus": art.get("status"),
        "blockers": art.get("blockers"), "defects": art.get("defects")}


def _b_neg(doc):
    doc["requirements"].append({"id": "FR-2", "kind": "functional", "statement": "Sync every note to the cloud.",
                                "priority": "must", "origin": "operator",
                                "sourceSpan": "remember stuff after i close it", "assumptionRefs": [],
                                "criteria": ["AC-1"]})


def _b_oov(doc):
    doc["requirements"].append({"id": "FR-2", "kind": "functional", "statement": "Export every note as a PDF.",
                                "priority": "must", "origin": "operator",
                                "sourceSpan": "remember stuff after i close it", "assumptionRefs": [],
                                "criteria": ["AC-1"]})


PROMPT_NO_SYNC = "make my app remember stuff after i close it, and never sync it anywhere"


def _b_con(doc):
    doc["requirements"].append({"id": "FR-2", "kind": "functional", "statement": "Sync every note to the cloud.",
                                "priority": "must", "origin": "assumption", "sourceSpan": "",
                                "assumptionRefs": ["ASM-1"], "criteria": ["AC-1"]})
    doc["assumptions"].append({"id": "ASM-1", "statement": "Users want backups.", "reversible": True,
                               "affects": ["FR-2"]})


def _b_pos(doc):
    doc["requirements"].append({"id": "FR-2", "kind": "functional",
                                "statement": "A note saved before closing is shown after reopening.",
                                "priority": "must", "origin": "operator",
                                "sourceSpan": "remember stuff after i close it", "assumptionRefs": [],
                                "criteria": ["AC-1"]})


def _strip_local(doc):
    for sec in doc["sections"]:
        sec["items"] = [i for i in sec["items"] if "computer only" not in i]


def _c_neg(doc):
    _strip_local(doc)
    doc["exclusions"].append({"capability": LOCAL, "reason": "Simplifies the design."})


def _c_pos(doc):
    _strip_local(doc)
    doc["requirements"][0]["statement"] = "The system shall keep notes on this computer: " + LOCAL
    doc["exclusions"].append({"capability": "Cloud sync", "reason": "The operator chose local-only storage."})


def test_predeclared_semantic_conservation_matrix(tmp_path, repo):
    measured = {}
    measured["A-neg"] = _conflict_case(tmp_path, repo, edit_constraints=False)
    measured["A-pos"] = _conflict_case(tmp_path, repo, edit_constraints=True)
    measured["A-alt"] = _conflict_case(tmp_path, repo, edit_constraints=False, target="scope", alt=True)
    measured["B-neg"] = _sdr_case(tmp_path, repo, "b-neg", _b_neg)
    measured["B-pos"] = _sdr_case(tmp_path, repo, "b-pos", _b_pos)
    measured["B-oov"] = _sdr_case(tmp_path, repo, "b-oov", _b_oov)
    measured["B-con"] = _sdr_case(tmp_path, repo, "b-con", _b_con, prompt=PROMPT_NO_SYNC)
    measured["C-neg"] = _sdr_case(tmp_path, repo, "c-neg", _c_neg)
    measured["C-pos"] = _sdr_case(tmp_path, repo, "c-pos", _c_pos)
    rows = []
    for case, expected in PREDECLARED.items():
        actual, detail = measured[case]
        rows.append({"case": case, "expected": expected, "actual": actual,
                     "falseAcceptance": expected == "reject" and actual == "accept",
                     "falseRejection": expected == "accept" and actual == "reject",
                     "knownLimit": KNOWN_LIMITS.get(case), "detail": detail})
    receipt = {"falseAcceptances": [r["case"] for r in rows if r["falseAcceptance"]],
               "falseRejections": [r["case"] for r in rows if r["falseRejection"]], "rows": rows}
    out = os.environ.get("CAPT_SEMANTIC_RECEIPT")
    if out:
        Path(out).write_text(json.dumps(receipt, indent=2, sort_keys=True, default=str) + "\n")
    # Only the declared limits may differ from the predeclared expectations.
    assert receipt["falseRejections"] == KNOWN_FALSE_REJECTIONS, json.dumps(rows, indent=2, default=str)
    assert receipt["falseAcceptances"] == KNOWN_FALSE_ACCEPTANCES, json.dumps(rows, indent=2, default=str)
    # Proven material mandatory-intent loss blocks readiness and says why.
    assert measured["A-neg"][1]["status"] == "blocked"
    b_neg = measured["B-neg"][1]
    assert b_neg["status"] == "blocked", b_neg
    assert any("B-SDR-SCOPE-UNSUPPORTED" in b and "FR-2 adds cloud_sync" in b for b in b_neg["blockers"]), b_neg
    b_con = measured["B-con"][1]
    assert b_con["status"] == "refused", b_con
    assert any("E-SDR-SCOPE-CONTRADICTS-OPERATOR" in d for d in b_con["defects"] or []), b_con
    c_neg = measured["C-neg"][1]
    assert any("Mandatory upstream constraint moved to exclusions" in b for b in c_neg["blockers"] or [])
