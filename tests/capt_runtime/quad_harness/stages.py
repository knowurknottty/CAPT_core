"""Exercise each capt.passes/1 stage alone, then OMNI->META and FORGE->SIGMA jointly.

Calls the real PassEngine / EngineeringCompilation / SDR admission code with a
scripted PassScript transport (NOT a model). Writes JSON receipts.

Usage: python3 -I stages.py <repo_root> <target_dir> <out_json>
"""
import copy
import json
import sys
from pathlib import Path

REPO, TARGET, OUT = Path(sys.argv[1]), Path(sys.argv[2]), Path(sys.argv[3])
sys.path.insert(0, str(REPO))
from capt_runtime.prompt_compiler import BoundedPromptCompilerRunner, CompilerProvider  # noqa: E402
from capt_runtime.prompt_compiler.engineering import EngineeringCompilation  # noqa: E402
from capt_runtime.prompt_compiler.models import PromptCompileRequest, PromptStageName  # noqa: E402
from capt_runtime.prompt_compiler.passes import (PassEngine, new_session, operator_corpus,  # noqa: E402
                                                 render_intent_prompt, sdr_handoff_block)
from tests.capt_runtime.pass_scripts import PassScript, finding, stage_output  # noqa: E402
from tests.capt_runtime.sdr_fixture import sdr_for_payload  # noqa: E402

TARGET.mkdir(parents=True, exist_ok=True)
(TARGET / "notes.py").write_text("NOTES = []\n")
PROMPT = "make my app remember stuff after i close it"
REQ = PromptCompileRequest(original_prompt=PROMPT, target_root=str(TARGET), mode="software-development",
                           pass_action="start")
PROVIDER = CompilerProvider("local", "scripted-pass-fixture", "local")
INTENT = stage_output("OMNI", outcome="Notes typed into the app are still there after it is reopened.",
                      constraints=("Notes stay on this computer only.",),
                      criteria=("A note typed before closing is shown after reopening.",))


def sigma(payload):
    return stage_output("SIGMA", sdr=sdr_for_payload(payload, feature="notes that survive a restart"))


def add(field, text):
    def edit(prev, payload):
        new = copy.deepcopy(prev)
        new[field] = [*new.get(field, []), text]
        return new, [{"findingId": "F-1", "action": "repaired", "note": "added " + field}]
    return edit


def engine(script):
    return PassEngine(BoundedPromptCompilerRunner(script), PROVIDER)


def summary(session, script):
    return {"calls": script.calls(),
            "lineage": [{k: e.get(k) for k in ("seq", "phase", "stage", "passNo", "step", "inputDigest",
                                               "outputDigest", "verdict", "findings", "repairs", "diff",
                                               "validation")} for e in session["lineage"]],
            "metering": session["metering"], "dissent": session["dissent"], "blockers": session["blockers"],
            "defects": session["defects"], "questions": session["questions"]}


def intent_complete_session():
    s = new_session(software_requested=True)
    s["intent"].update(drafted=True, artifact=dict(INTENT, **{"stage": "OMNI"}), passesCompleted=3)
    s["conservation"].update(criteria=list(INTENT["successCriteria"]), constraints=list(INTENT["constraints"]),
                             inputs=[])
    s["phase"] = "engineering"
    s["software"]["enabled"] = True
    return s


out = {}

# OMNI alone: draft only.
sc = PassScript({"OMNI": INTENT})
s = new_session(software_requested=True)
engine(sc)._omni_draft(s, REQ)
out["OMNI-alone"] = {**summary(s, sc), "artifact": s["intent"]["artifact"]}

# META alone: one critique of a fixed OMNI artifact.
sc = PassScript({}, critiques={("META", 1): [finding(kind="omission", severity="minor", target="successCriteria",
                                                     detail="no criterion for an empty note")]})
s = new_session(software_requested=True)
crit = engine(sc)._critique(s, REQ, PromptStageName.META, 1, INTENT)
out["META-alone"] = {**summary(s, sc), "critique": crit,
                     "consumedArtifactEqualsInput": sc.seen[0]["stageContext"]["artifact"] == INTENT}

# FORGE alone: draft + 3 passes on a completed intent.
sc = PassScript({"FORGE": stage_output("FORGE", outcome="Persist notes to a local file; load on start.")},
                critiques={("FORGE", 1): [finding(detail="no crash bound")]},
                repairs={("FORGE", 1): add("constraints", "A crash loses at most the note being typed.")})
s = intent_complete_session()
eng = EngineeringCompilation(operator_corpus(PROMPT, s), str(TARGET))
eng.seed(criteria=s["conservation"]["criteria"], constraints=s["conservation"]["constraints"], inputs=[])
res, prompt = engine(sc)._engineering_stage(s, REQ, eng, PromptStageName.FORGE,
                                            render_intent_prompt(PROMPT, s), PromptStageName.OMNI)
out["FORGE-alone"] = {**summary(s, sc), "admitted": res is not None, "forgePrompt": prompt}

# SIGMA alone: draft + 3 passes from that FORGE prompt.
sc = PassScript({"SIGMA": sigma})
s2 = intent_complete_session()
_, sprompt, art = engine(sc)._sigma_stage(s2, REQ, eng, prompt, operator_corpus(PROMPT, s2))
out["SIGMA-alone"] = {**summary(s2, sc), "sdrStatus": art["status"], "sdrDigest": art["documentDigest"],
                      "sdrMarkdown": art["markdown"], "handoff": sdr_handoff_block(art)}

# OMNI -> META jointly: full intent phase.
sc = PassScript({"OMNI": INTENT}, critiques={("META", 2): [finding(detail="empty note")]},
                repairs={("OMNI", 2): add("successCriteria", "An empty note is not saved.")})
s = new_session(software_requested=True)
engine(sc).run_intent(s, REQ)
out["OMNI-META"] = {**summary(s, sc), "phase": s["phase"], "finalIntent": s["intent"]["artifact"],
                    "renderedPrompt": render_intent_prompt(PROMPT, s)}

# FORGE -> SIGMA jointly: full engineering phase.
sc = PassScript({"FORGE": stage_output("FORGE"), "SIGMA": sigma},
                critiques={("SIGMA", 1): [finding(detail="no AC for a crash during save")]},
                repairs={("SIGMA", 1): lambda prev, pl: (
                    {**prev, "sdr": {**prev["sdr"], "acceptanceCriteria": [
                        *prev["sdr"]["acceptanceCriteria"],
                        {"id": "AC-2", "predicate": "After a forced kill during save, saved notes load",
                         "method": "automated test", "threshold": "100% of listed cases"}]}},
                    [{"findingId": "F-1", "action": "repaired", "note": "added AC-2"}])})
s = intent_complete_session()
art, _e, fprompt = engine(sc).run_engineering(s, REQ, operator_corpus(PROMPT, s))
out["FORGE-SIGMA-orphan-AC-refused"] = {**summary(s, sc), "phase": s["phase"], "sdrStatus": art["status"],
                      "acIds": [a["id"] for a in art["document"]["acceptanceCriteria"]],
                      "sdrDigest": art["documentDigest"]}

# FORGE -> SIGMA jointly, correct repair: AC-2 linked from FR-1.
def link_ac2(prev, pl):
    doc = copy.deepcopy(prev["sdr"])
    doc["acceptanceCriteria"].append({"id": "AC-2", "predicate": "After a forced kill during save, saved notes load",
                                      "method": "automated test", "threshold": "100% of listed cases"})
    doc["requirements"][0]["criteria"].append("AC-2")
    return {**prev, "sdr": doc}, [{"findingId": "F-1", "action": "repaired", "note": "added AC-2 owned by FR-1"}]


sc = PassScript({"FORGE": stage_output("FORGE"), "SIGMA": sigma},
                critiques={("SIGMA", 1): [finding(detail="no AC for a crash during save")]},
                repairs={("SIGMA", 1): link_ac2})
s = intent_complete_session()
art, _e, fprompt = engine(sc).run_engineering(s, REQ, operator_corpus(PROMPT, s))
out["FORGE-SIGMA"] = {**summary(s, sc), "phase": s["phase"], "sdrStatus": art["status"],
                      "acIds": [a["id"] for a in art["document"]["acceptanceCriteria"]],
                      "sdrDigest": art["documentDigest"], "sdr": art["document"]}

OUT.write_text(json.dumps(out, indent=2, sort_keys=True, default=str))
for k, v in out.items():
    print(k, "calls=", v["calls"], "defects=", v["defects"], "blockers=", len(v["blockers"]),
          {x: v[x] for x in ("phase", "sdrStatus", "acIds", "admitted") if x in v})
