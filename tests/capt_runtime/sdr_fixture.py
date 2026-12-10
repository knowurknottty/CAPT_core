"""Scripted SIGMA SDR fixtures for deterministic tests.

These stand in for a model. They are NOT evidence of model quality: they
exercise CAPT's deterministic SDR admission, conservation and lifecycle code.
``sdr_for_payload`` reads the conserved contract that CAPT itself hands to
SIGMA (stageContext.conservedContract), so a fixture SDR carries exactly what
the compiler requires, and tests can then break one property at a time.
"""
from __future__ import annotations

from typing import Any, Dict, Mapping, Sequence


def build_sdr(
    original_prompt: str,
    *,
    title: str = "Design",
    operator_span: str | None = None,
    criteria: Sequence[str] = (),
    constraints: Sequence[str] = (),
    inputs: Sequence[str] = (),
    feature: str = "the requested behaviour",
) -> Dict[str, Any]:
    span = operator_span if operator_span is not None else original_prompt.split(".")[0].strip()
    carried = [*criteria, *constraints, *inputs]
    return {
        "title": title,
        "sections": [
            {"key": "purpose", "status": "populated", "items": ["Deliver " + feature + "."], "reason": ""},
            {"key": "stakeholders", "status": "populated", "items": ["Operator who requested the change."], "reason": ""},
            {"key": "architecture", "status": "populated", "items": ["Single module change behind the existing interface."], "reason": ""},
            {"key": "data", "status": "not_applicable", "items": [], "reason": "No persistent data is introduced."},
            {"key": "integrations", "status": "not_applicable", "items": [], "reason": "No external integration is in scope."},
            {"key": "operations", "status": "populated", "items": ["Failure surfaces as a typed error; no retry."], "reason": ""},
            {"key": "verification", "status": "populated", "items": ["Unit tests run in CI.", *carried], "reason": ""},
            {"key": "risks", "status": "populated", "items": ["Behaviour change for existing callers."], "reason": ""},
        ],
        "requirements": [
            {"id": "FR-1", "kind": "functional", "statement": "The system shall provide " + feature + ".",
             "priority": "must", "origin": "operator", "sourceSpan": span,
             "assumptionRefs": [], "criteria": ["AC-1"]},
        ],
        "acceptanceCriteria": [
            {"id": "AC-1", "predicate": "A regression test exercising " + feature + " passes",
             "method": "automated test", "threshold": "100% of listed cases"},
        ],
        "assumptions": [],
        "openQuestions": [],
        "decisions": [],
        "exclusions": [],
    }


def sdr_for_payload(
    payload: Mapping[str, Any], own: Mapping[str, Any] | None = None, **overrides: Any
) -> Dict[str, Any]:
    """SDR carrying CAPT's conserved contract plus SIGMA's own items."""
    conserved = (payload.get("stageContext") or {}).get("conservedContract") or {}
    own = own or {}
    return build_sdr(
        payload["originalPrompt"],
        criteria=[*conserved.get("successCriteria", ()), *own.get("successCriteria", ())],
        constraints=[*conserved.get("constraints", ()), *own.get("constraints", ())],
        inputs=[*conserved.get("inputs", ()), *own.get("inputs", ())],
        **overrides,
    )
