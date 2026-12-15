"""Scripted, pass-aware compiler transports for capt.passes/1 tests.

Not a model. A ``PassScript`` answers each payload the runtime sends:

* ``step == "draft"``: the stage's scripted draft output;
* ``step == "critique"``: the scripted findings for ``(stage, pass)``, or
  ``no_defects``;
* ``step == "repair"``: a scripted edit of the stage's previous output for
  ``(stage, pass)`` plus repairs entries, or the previous output unchanged.

Every payload is logged in ``seen`` so tests can assert the exact ordered
calls, what each step consumed and that nothing was re-dispatched.
"""
from __future__ import annotations

import copy
from typing import Any, Callable, Dict, List, Mapping, Optional, Tuple


def finding(kind="weak_spot", severity="minor", target="contract", detail="detail",
            needs_operator=False, question=""):
    return {"kind": kind, "severity": severity, "target": target, "detail": detail,
            "needsOperator": needs_operator, "question": question}


class PassScript:
    def __init__(self, drafts: Mapping[str, Mapping[str, Any]], *,
                 critiques: Optional[Mapping[Tuple[str, int], List[Mapping[str, Any]]]] = None,
                 repairs: Optional[Mapping[Tuple[str, int], Callable[[Dict[str, Any], Mapping[str, Any]],
                                                                       Tuple[Dict[str, Any], List[Mapping[str, Any]]]]]] = None,
                 usage: Optional[Mapping[str, Any]] = None) -> None:
        # A draft is a fixed output, or a callable(payload) -> output (e.g. an
        # SDR built from the conserved contract CAPT hands to SIGMA).
        self.drafts = dict(drafts)
        self.critiques = dict(critiques or {})
        self.repairs = dict(repairs or {})
        self.last: Dict[str, Dict[str, Any]] = {}
        self.seen: List[Dict[str, Any]] = []
        self.last_usage = dict(usage) if usage else None

    def __call__(self, payload: Mapping[str, Any]) -> Mapping[str, Any]:
        self.seen.append(copy.deepcopy(dict(payload)))
        stage, step, k = payload["stage"], payload.get("step", "draft"), payload.get("pass", 0)
        if step == "draft":
            draft = self.drafts[stage]
            out = copy.deepcopy(draft(payload) if callable(draft) else dict(draft))
            self.last[stage] = out
            return copy.deepcopy(out)
        if step == "critique":
            found = [dict(f) for f in self.critiques.get((stage, k), [])]
            return {"stage": stage, "step": "critique",
                    "verdict": "defects_found" if found else "no_defects", "findings": found}
        if step == "repair":
            prev = copy.deepcopy(self.last[stage])
            edit = self.repairs.get((stage, k))
            if edit is None:
                new, entries = prev, [{"findingId": f["id"], "action": "declined", "note": "scripted: no change"}
                                      for f in payload.get("stageContext", {}).get("critique", [])]
            else:
                new, entries = edit(prev, payload)
            self.last[stage] = copy.deepcopy(new)
            return {**copy.deepcopy(new), "repairs": list(entries)}
        raise AssertionError("unexpected step %r" % step)

    def calls(self) -> List[Tuple[str, str, int]]:
        return [(p["stage"], p.get("step", "draft"), p.get("pass", 0)) for p in self.seen]


def stage_output(stage: str, *, outcome="Build the requested thing.", scope="As requested.",
                 inputs=(), outputs=("deliverable",), constraints=(), criteria=("It works as described.",),
                 ambiguities=(), assumptions=(), blocking=(), sdr=None) -> Dict[str, Any]:
    out = {"stage": stage, "outcome": outcome, "scope": scope, "inputs": list(inputs),
           "outputs": list(outputs), "constraints": list(constraints), "successCriteria": list(criteria),
           "ambiguities": list(ambiguities), "blockingQuestions": list(blocking),
           "assumptions": list(assumptions), "requestedCapabilities": []}
    if sdr is not None:
        out["sdr"] = sdr
    return out


def intent_passes(n: int = 3, repaired=(1, 2, 3)) -> List[Tuple[str, str, int]]:
    """Expected provider calls. A pass whose critique finds nothing dispatches no repair."""
    out = [("OMNI", "draft", 0)]
    for k in range(1, n + 1):
        out.append(("META", "critique", k))
        if k in repaired:
            out.append(("OMNI", "repair", k))
    return out


def engineering_passes(forge_repaired=(1, 2, 3), sigma_repaired=(1, 2, 3)) -> List[Tuple[str, str, int]]:
    out = []
    for stage, repaired in (("FORGE", forge_repaired), ("SIGMA", sigma_repaired)):
        out.append((stage, "draft", 0))
        for k in (1, 2, 3):
            out.append((stage, "critique", k))
            if k in repaired:
                out.append((stage, "repair", k))
    return out


def pass_aware(transport: Callable[[Mapping[str, Any]], Mapping[str, Any]]) -> Callable[[Mapping[str, Any]], Mapping[str, Any]]:
    """Adapt a legacy single-shot stage transport to capt.passes/1.

    Drafts and repairs come from ``transport`` (a repair returns the same
    stage output, with no repair claimed); every critique finds no defects.
    This exercises the protocol's honest no-op path: no fake repairs.
    """
    def call(payload: Mapping[str, Any]) -> Mapping[str, Any]:
        step = payload.get("step", "draft")
        if step == "critique":
            return {"stage": payload["stage"], "step": "critique", "verdict": "no_defects", "findings": []}
        out = dict(transport(payload))
        if step == "repair":
            out["repairs"] = []
        return out
    return call
