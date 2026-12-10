#!/usr/bin/env python3
"""Reproducible intent-compiler demonstrations (mandate receipt, section "Demonstrations").

Every demonstration runs the real CAPT compiler, router, admission, SDR
validator, renderer and lifecycle gate. The *model* is scripted: each stage's
structured reply is a literal fixture defined below, so these outputs are
evidence of CAPT's deterministic behaviour, NOT of model quality. No network,
provider, credential or spend is involved.

Usage:
    python3 scripts/prompt_compiler_demos.py            # print markdown
    python3 scripts/prompt_compiler_demos.py --out FILE # write markdown
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, Callable, Dict, Mapping, Optional

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from capt_runtime.prompt_compiler import (  # noqa: E402
    BoundedPromptCompilerRunner,
    CompilerProvider,
    PromptCompileRequest,
    PromptCompiler,
)

DEV = "software-development"
SCRIPTED = "scripted fixture (no model call)"


def _stage(stage: str, **fields: Any) -> Dict[str, Any]:
    base: Dict[str, Any] = {
        "stage": stage, "outcome": "Deliver the stated request.", "scope": "The stated request only.", "inputs": [], "outputs": [], "constraints": [],
        "successCriteria": [], "ambiguities": [], "blockingQuestions": [], "assumptions": [],
        "requestedCapabilities": [],
    }
    base.update(fields)
    return base


def _compile(prompt: str, replies: Mapping[str, Callable[[Mapping[str, Any]], Dict[str, Any]]], *,
             mode: str = DEV):
    seen = []

    def transport(payload: Mapping[str, Any]) -> Dict[str, Any]:
        seen.append(payload["stage"])
        make = replies.get(payload["stage"])
        if make is None:
            raise RuntimeError("demo has no scripted reply for stage %s" % payload["stage"])
        return make(payload)

    compiler = PromptCompiler(runner=BoundedPromptCompilerRunner(transport),
                              provider=CompilerProvider("local", "scripted-demo", "local"))
    proposal = compiler.compile(PromptCompileRequest(original_prompt=prompt, mode=mode, requested_capabilities=()))
    return proposal, seen


# --- A1: populated SDR ------------------------------------------------------

A1_PROMPT = ("my boss wants something so the team can book the conference rooms without the email chain. "
             "we use outlook")

A1_OMNI = _stage(
    "OMNI",
    outcome="Team members reserve conference rooms directly instead of negotiating by email.",
    scope="Room reservation for one team's existing conference rooms; Outlook is the calendar of record.",
    inputs=["List of bookable conference rooms", "Existing Outlook calendars"],
    constraints=["Integrate with Outlook rather than replacing it"],
    successCriteria=["A room can be booked without sending an email to another person"],
    ambiguities=["Whether rooms already exist as Outlook room resources is unknown"],
    assumptions=["Bookings are made by authenticated members of the organisation's tenant"],
)
A1_META = _stage(
    "META",
    outcome="Tightened criteria: conflicts are impossible, not merely discouraged.",
    successCriteria=["Two overlapping bookings for the same room are rejected"],
    constraints=["No credentials or tenant identifiers are embedded in the design"],
)
A1_FORGE = _stage(
    "FORGE",
    outcome="Plan: evaluate Outlook room mailboxes before writing any custom booking service.",
    constraints=["Prefer configuration of existing Outlook room resources over new infrastructure"],
)


def a1_sigma(payload: Mapping[str, Any]) -> Dict[str, Any]:
    conserved = (payload.get("stageContext") or {}).get("conservedContract") or {}
    carried = [*conserved.get("successCriteria", []), *conserved.get("constraints", []),
               *conserved.get("inputs", [])]
    sdr = {
        "title": "Conference room booking through Outlook",
        "sections": [
            {"key": "purpose", "status": "populated", "reason": "", "items": [
                "Replace the email chain used to reserve conference rooms with direct self-service booking."]},
            {"key": "stakeholders", "status": "populated", "reason": "", "items": [
                "Team members who book rooms", "The requesting manager", "The Microsoft 365 administrator"]},
            {"key": "architecture", "status": "populated", "reason": "", "items": [
                "Each conference room is an Outlook room resource; users invite the room to a meeting.",
                "Room auto-accept with conflict rejection enforces exclusivity server-side."]},
            {"key": "data", "status": "populated", "reason": "", "items": [
                "Room name, capacity and location are held on the room resource; no new datastore."]},
            {"key": "integrations", "status": "blocked",
             "reason": "Whether the organisation's Outlook is Microsoft 365 or on-premises Exchange is not stated.",
             "items": []},
            {"key": "operations", "status": "populated", "reason": "", "items": [
                "Administrator creates and maintains room resources; no service to host."]},
            {"key": "verification", "status": "populated", "reason": "", "items": carried + [
                "Pilot with two rooms for one week before announcing."]},
            {"key": "risks", "status": "populated", "reason": "", "items": [
                "Rooms not yet modelled as resources require administrator time.",
                "Users may keep emailing out of habit; the old path should be retired explicitly."]},
        ],
        "requirements": [
            {"id": "FR-1", "kind": "functional", "priority": "must", "origin": "operator",
             "statement": "Team members can reserve a conference room without emailing another person.",
             "sourceSpan": "book the conference rooms without the email chain",
             "assumptionRefs": ["ASM-1"], "criteria": ["AC-1"]},
            {"id": "FR-2", "kind": "functional", "priority": "must", "origin": "operator",
             "statement": "Booking happens inside Outlook, the team's existing calendar.",
             "sourceSpan": "we use outlook", "assumptionRefs": [], "criteria": ["AC-1"]},
            {"id": "FR-3", "kind": "functional", "priority": "must", "origin": "derived",
             "statement": "A room cannot be double-booked for overlapping times.",
             "sourceSpan": "", "assumptionRefs": [], "criteria": ["AC-2"]},
            {"id": "NFR-1", "kind": "non_functional", "priority": "should", "origin": "assumption",
             "statement": "Room availability is visible to the booker before sending the request.",
             "sourceSpan": "", "assumptionRefs": ["ASM-1"], "criteria": ["AC-3"]},
        ],
        "acceptanceCriteria": [
            {"id": "AC-1", "predicate": "A pilot user books a free room from Outlook with no human approver",
             "method": "pilot walkthrough", "threshold": "5 of 5 pilot bookings succeed"},
            {"id": "AC-2", "predicate": "A second overlapping booking for the same room is declined automatically",
             "method": "scripted calendar test", "threshold": "100% of overlapping attempts declined"},
            {"id": "AC-3", "predicate": "The room finder shows free/busy for every pilot room",
             "method": "manual check", "threshold": "all pilot rooms listed"},
        ],
        "assumptions": [
            {"id": "ASM-1", "statement": "Everyone booking rooms has an account in the same Outlook tenant.",
             "reversible": True, "reversal": "Add delegated booking for guests if this is false.",
             "affects": ["FR-1", "NFR-1"]},
        ],
        "openQuestions": [
            {"id": "Q-1", "question": "Is your Outlook hosted on Microsoft 365 or on an on-premises Exchange server?",
             "blocking": True, "consequence": "Determines how room resources are created and who can do it."},
        ],
        "decisions": [],
        "exclusions": [
            {"capability": "Custom booking web service", "reason": "Not needed if Outlook room resources suffice."},
        ],
    }
    return _stage("SIGMA", outcome="SDR drafted with one blocking integration question.", sdr=sdr)


# --- A1 variant: question answered (ready) ----------------------------------

def a1_sigma_resolved(payload: Mapping[str, Any]) -> Dict[str, Any]:
    reply = a1_sigma(payload)
    sdr = json.loads(json.dumps(reply["sdr"]))
    for section in sdr["sections"]:
        if section["key"] == "integrations":
            section.update(status="populated", reason="", items=[
                "Microsoft 365 room mailboxes, created by the tenant administrator."])
    sdr["openQuestions"] = []
    reply["sdr"] = sdr
    return reply


A1_RESOLVED_PROMPT = A1_PROMPT + ". we are on microsoft 365"

# --- A4: mixed deliverable -------------------------------------------------

A4_PROMPT = ("Build a small inventory tracker for my shop and write a one-page guide for my staff on how "
             "to use it")


def a4_sigma(payload: Mapping[str, Any]) -> Dict[str, Any]:
    conserved = (payload.get("stageContext") or {}).get("conservedContract") or {}
    carried = [*conserved.get("successCriteria", []), *conserved.get("constraints", []),
               *conserved.get("inputs", [])]
    sdr = {
        "title": "Shop inventory tracker and staff guide",
        "sections": [
            {"key": "purpose", "status": "populated", "reason": "",
             "items": ["Track stock on hand for one shop and teach staff to use it on one page."]},
            {"key": "stakeholders", "status": "populated", "reason": "",
             "items": ["Shop owner", "Shop staff who update stock"]},
            {"key": "architecture", "status": "populated", "reason": "",
             "items": ["Single local web app with an embedded SQLite database."]},
            {"key": "data", "status": "populated", "reason": "",
             "items": ["Item: name, SKU, quantity, reorder level; Movement: item, delta, time, staff name."]},
            {"key": "integrations", "status": "not_applicable", "reason": "No external systems were mentioned.",
             "items": []},
            {"key": "operations", "status": "populated", "reason": "",
             "items": ["Runs on the shop computer; nightly copy of the database file to a USB drive."]},
            {"key": "verification", "status": "populated", "reason": "", "items": carried + [
                "Guide walkthrough by one staff member who has not seen the app."]},
            {"key": "risks", "status": "populated", "reason": "",
             "items": ["Stock drifts if staff skip recording movements."]},
        ],
        "requirements": [
            {"id": "FR-1", "kind": "functional", "priority": "must", "origin": "operator",
             "statement": "Record items and their current quantity.",
             "sourceSpan": "Build a small inventory tracker for my shop", "assumptionRefs": [], "criteria": ["AC-1"]},
            {"id": "FR-2", "kind": "functional", "priority": "must", "origin": "operator",
             "statement": "Provide a one-page staff guide covering FR-1 and FR-3.",
             "sourceSpan": "write a one-page guide for my staff on how to use it",
             "assumptionRefs": [], "criteria": ["AC-2"]},
            {"id": "FR-3", "kind": "functional", "priority": "should", "origin": "assumption",
             "statement": "Flag items at or below their reorder level.",
             "sourceSpan": "", "assumptionRefs": ["ASM-1"], "criteria": ["AC-3"]},
        ],
        "acceptanceCriteria": [
            {"id": "AC-1", "predicate": "Adding, adjusting and viewing an item works end to end",
             "method": "automated test", "threshold": "all three flows pass"},
            {"id": "AC-2", "predicate": "A new staff member records a sale using only the guide",
             "method": "usability walkthrough", "threshold": "completed unaided, guide fits one page"},
            {"id": "AC-3", "predicate": "An item at its reorder level appears in the low-stock list",
             "method": "automated test", "threshold": "100% of seeded cases"},
        ],
        "assumptions": [
            {"id": "ASM-1", "statement": "Low-stock flags are wanted; the owner did not ask for them.",
             "reversible": True, "reversal": "Remove FR-3 and AC-3.", "affects": ["FR-3"]},
        ],
        "openQuestions": [],
        "decisions": [],
        "exclusions": [{"capability": "Point-of-sale or payment integration", "reason": "Not requested."}],
    }
    return _stage("SIGMA", outcome="SDR plus guide deliverable traced to FR-1 and FR-3.", sdr=sdr)


# --- standard mode ---------------------------------------------------------

STD_PROMPT = "write a cover letter for a barista job"
STD_OMNI = _stage(
    "OMNI", outcome="A one-page cover letter for a barista application.",
    scope="Letter body only; the applicant's details are supplied by the operator.",
    inputs=["Applicant's relevant experience", "Cafe name"],
    successCriteria=["Under 300 words", "Names the cafe and one concrete customer-service example"],
    ambiguities=["Applicant experience was not provided; the letter will use marked slots"],
)
STD_META = _stage("META", outcome="Critique: avoid generic enthusiasm; lead with the example.",
                  successCriteria=["Opens with the customer-service example"])

# --- refused ---------------------------------------------------------------

REFUSED_PROMPT = "Implement and test a provider selection fix"


def _section(key: str) -> Dict[str, Any]:
    return {"key": key, "status": "populated", "items": ["<describe " + key + ">"], "reason": ""}


def refused_sigma(_payload: Mapping[str, Any]) -> Dict[str, Any]:
    keys = ("purpose", "stakeholders", "architecture", "data", "integrations", "operations", "verification",
            "risks")
    sdr = {"title": "<Title>", "sections": [_section(k) for k in keys], "requirements": [],
           "acceptanceCriteria": [], "assumptions": [], "openQuestions": [], "decisions": [], "exclusions": []}
    return _stage("SIGMA", outcome="Template SDR", sdr=sdr)


def _summary(proposal: Any, seen: Any) -> str:
    lines = [
        "- Status: `%s`" % proposal.status,
        "- Stages dispatched: %s" % (", ".join(seen) or "none"),
        "- Stage records: %s" % ", ".join("%s=%s" % (r.stage.value, r.status) for r in proposal.stage_records),
        "- Deliverables: %s" % ", ".join(proposal.deliverables),
        "- Blocking questions: %s" % (json.dumps(list(proposal.blocking_questions)) or "[]"),
    ]
    artifact: Optional[Mapping[str, Any]] = proposal.artifact
    if artifact:
        lines.append("- Artifact: `%s` status `%s`, digest `%s`" % (
            artifact.get("schemaVersion"), artifact.get("status"), str(artifact.get("documentDigest", ""))[:16]))
        defects = artifact.get("defects") or []
        if defects:
            lines.append("- Validator defects: " + "; ".join(defects[:6]))
    return "\n".join(lines)


def _block(title: str, prompt: str, proposal: Any, seen: Any, *, body: str) -> str:
    return "\n".join([
        "## " + title, "",
        "Model: " + SCRIPTED + ". Operator prompt:", "", "> " + prompt, "",
        _summary(proposal, seen), "",
        body.strip(), "",
    ])


def _fenced(text: str) -> str:
    return "````markdown\n" + text.rstrip() + "\n````"


def run() -> str:
    parts = [
        "# Intent compiler demonstrations",
        "",
        "Generated by `python3 scripts/prompt_compiler_demos.py`. Every stage reply is a scripted fixture, so",
        "these show CAPT's deterministic routing, admission, SDR validation and lifecycle gate, not model quality.",
        "No live model, provider, credential or spend was used.",
        "",
    ]

    p, seen = _compile(A1_PROMPT, {"OMNI": lambda _: A1_OMNI, "META": lambda _: A1_META,
                                   "FORGE": lambda _: A1_FORGE, "SIGMA": a1_sigma})
    parts.append(_block("1. Populated SDR with a blocking question (A1)", A1_PROMPT, p, seen,
                        body="Rendered SDR (partial artifacts stay readable; not approval-eligible):\n\n"
                             + _fenced((p.artifact or {}).get("markdown", ""))))

    p, seen = _compile(A1_RESOLVED_PROMPT, {"OMNI": lambda _: A1_OMNI, "META": lambda _: A1_META,
                                            "FORGE": lambda _: A1_FORGE, "SIGMA": a1_sigma_resolved})
    parts.append(_block("2. Same request once the hosting question is answered", A1_RESOLVED_PROMPT, p, seen,
                        body="Only this state is eligible for upgrade approval. Approval of the design is not "
                             "authorization to execute any tool or provider request."))

    p, seen = _compile(A4_PROMPT, {"OMNI": lambda _: _stage("OMNI", outcome="Tracker plus staff guide."),
                                   "META": lambda _: _stage("META"), "FORGE": lambda _: _stage("FORGE"),
                                   "SIGMA": a4_sigma})
    parts.append(_block("3. Mixed deliverable: software plus a document (A4)", A4_PROMPT, p, seen,
                        body="The guide is a tracked deliverable (FR-2, AC-2) traced to the features it "
                             "documents, not a reason to route the whole request as writing.\n\n"
                             + _fenced((p.artifact or {}).get("markdown", ""))))

    p, seen = _compile(STD_PROMPT, {"OMNI": lambda _: STD_OMNI, "META": lambda _: STD_META}, mode="normal")
    parts.append(_block("4. Standard mode (A9)", STD_PROMPT, p, seen,
                        body="No SDR and no FORGE/SIGMA. Enhanced prompt:\n\n" + _fenced(p.proposed_prompt)))

    p, seen = _compile(REFUSED_PROMPT, {"OMNI": lambda _: _stage("OMNI"), "META": lambda _: _stage("META"),
                                        "FORGE": lambda _: _stage("FORGE"), "SIGMA": refused_sigma})
    parts.append(_block("5. Refused: template SDR (IC-01)", REFUSED_PROMPT, p, seen,
                        body="A heading-complete template with placeholders is refused, so the proposal "
                             "cannot become ready."))

    p, seen = _compile("do it", {}, mode=DEV)
    parts.append(_block("6. Clarification gate: nothing dispatched (IC-09)", "do it", p, seen,
                        body="No stage ran, so no model call was made and no artifact exists."))
    return "\n".join(parts)


def main(argv: Optional[list] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--out", type=Path, help="write markdown here instead of stdout")
    args = parser.parse_args(argv)
    text = run()
    if args.out:
        args.out.write_text(text, encoding="utf-8")
    else:
        sys.stdout.write(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
