"""Software Design Requirements (SDR): typed artifact, deterministic validation, rendering.

For software-design routes the deliverable is a populated SDR, not a prompt
asking a future agent to write one (IC-01). SIGMA proposes the document; this
module decides, without any model, whether that document is admissible:

* structure: every SDR section key is present once and is ``populated`` with
  content, or ``not_applicable`` / ``blocked`` with a stated reason;
* traceability: every requirement names at least one acceptance criterion
  that exists, and every criterion is owned by at least one requirement;
* provenance: a requirement attributed to the operator must quote an exact
  span of the operator's original prompt (byte-for-byte substring). A model
  cannot attribute intent to the operator that the operator did not state;
* decisions: ``operator_decided`` requires an exact operator quote too;
  anything else is open and blocks approval;
* conservation (IC-06/IC-08): every criterion, constraint and admitted input
  carried by earlier stages appears in the SDR (exact text after whitespace
  normalization) or is listed under ``exclusions`` with a reason;
* placeholders: an all-placeholder statement (``TBD``, ``...``, ``<fill>``)
  or identical statements across requirements are template output and fail.

Validation produces defects (artifact not admitted) and blockers (artifact
admitted as a partial document, not eligible for approval). Rendering is a
pure projection of the validated structure; the Markdown never contains
anything the structure does not.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import re
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

from .operator_scope import OperatorScope
from ..contracts import digest
from .models import _FORBIDDEN_MODEL_CHARS, _identity_key

SDR_SCHEMA_VERSION = "capt.sdr/1"
SDR_KIND = "software_design_requirements"

SECTION_KEYS: Tuple[str, ...] = (
    "purpose",          # problem statement, outcomes, non-goals
    "stakeholders",     # users, roles, environments, trust boundaries
    "architecture",     # components, interfaces, data flow, alternatives
    "data",             # entities, lifecycle, retention, access, migration
    "integrations",     # external interfaces, auth, versions, error cases
    "operations",       # failure model, observability, rollback, limits
    "verification",     # test environment, negative controls, evidence
    "risks",            # risks and unresolved contradictions
)
SECTION_STATUSES = ("populated", "not_applicable", "blocked")
PRIORITIES = ("must", "should", "could")
ORIGINS = ("operator", "assumption", "derived")
DECISION_STATUSES = ("operator_decided", "proposed", "open")
REQUIREMENT_KINDS = ("functional", "non_functional")

_MAX_ITEMS = 64
_MAX_TEXT = 2048
_ID = re.compile(r"^(FR|NFR|AC|ASM|Q|DEC)-[0-9]{1,3}$")
_PLACEHOLDER = re.compile(r"^\s*(?:tbd|tbc|todo|n/?a|none|\.{3}|…|<[^>]*>|\[[^\]]*\]|-+)\s*\.?\s*$", re.I)


def sdr_wire_schema() -> Dict[str, Any]:
    """Strict JSON schema for SIGMA's ``sdr`` object (all properties required)."""
    text = {"type": "string"}
    strings = {"type": "array", "items": text}

    def obj(props: Mapping[str, Any]) -> Dict[str, Any]:
        return {"type": "object", "additionalProperties": False,
                "required": list(props), "properties": dict(props)}

    return obj({
        "title": text,
        "sections": {"type": "array", "items": obj({
            "key": {"type": "string", "enum": list(SECTION_KEYS)},
            "status": {"type": "string", "enum": list(SECTION_STATUSES)},
            "items": strings,
            "reason": text,
        })},
        "requirements": {"type": "array", "items": obj({
            "id": text,
            "kind": {"type": "string", "enum": list(REQUIREMENT_KINDS)},
            "statement": text,
            "priority": {"type": "string", "enum": list(PRIORITIES)},
            "origin": {"type": "string", "enum": list(ORIGINS)},
            "sourceSpan": text,
            "assumptionRefs": strings,
            "criteria": strings,
        })},
        "acceptanceCriteria": {"type": "array", "items": obj({
            "id": text, "predicate": text, "method": text, "threshold": text,
        })},
        "assumptions": {"type": "array", "items": obj({
            "id": text, "statement": text, "reversible": {"type": "boolean"},
            "reversal": text, "affects": strings,
        })},
        "openQuestions": {"type": "array", "items": obj({
            "id": text, "question": text, "blocking": {"type": "boolean"}, "consequence": text,
        })},
        "decisions": {"type": "array", "items": obj({
            "id": text, "question": text, "options": strings,
            "status": {"type": "string", "enum": list(DECISION_STATUSES)},
            "operatorSpan": text,
        })},
        "exclusions": {"type": "array", "items": obj({"capability": text, "reason": text})},
        # Optional locally (capt.sdr/1 producers may omit it); strict wire
        # schemas list every property as required.
        "tradeoffs": {"type": "array", "items": obj({
            "subject": text, "chosen": text, "alternatives": strings, "rationale": text,
        })},
    })


@dataclass(frozen=True)
class SDRValidation:
    defects: Tuple[str, ...]      # artifact not admissible
    blockers: Tuple[str, ...]     # admissible partial document; not approvable

    @property
    def admitted(self) -> bool:
        return not self.defects

    @property
    def status(self) -> str:
        if self.defects:
            return "invalid"
        return "blocked" if self.blockers else "valid"


class _Collector:
    def __init__(self) -> None:
        self.defects: List[str] = []

    def add(self, code: str, detail: str) -> None:
        if len(self.defects) < 128:
            self.defects.append("[%s] %s" % (code, detail))


def _text(value: Any, where: str, out: _Collector, *, allow_empty: bool = False) -> str:
    if not isinstance(value, str):
        out.add("E-SDR-TYPE", "%s must be a string" % where)
        return ""
    if _FORBIDDEN_MODEL_CHARS.search(value):
        out.add("E-SDR-CONTROL-CHAR", "%s contains forbidden control or bidi characters" % where)
        return ""
    if len(value) > _MAX_TEXT:
        out.add("E-SDR-BOUND", "%s exceeds %d characters" % (where, _MAX_TEXT))
        return ""
    value = " ".join(value.split("\n"))
    if not allow_empty and not value.strip():
        out.add("E-SDR-EMPTY", "%s must not be empty" % where)
    return value.strip()


def _list(value: Any, where: str, out: _Collector) -> List[Any]:
    if not isinstance(value, list):
        out.add("E-SDR-TYPE", "%s must be a list" % where)
        return []
    if len(value) > _MAX_ITEMS:
        out.add("E-SDR-BOUND", "%s exceeds %d items" % (where, _MAX_ITEMS))
        return value[:_MAX_ITEMS]
    return value


def _obj(value: Any, where: str, keys: Sequence[str], out: _Collector) -> Dict[str, Any]:
    if not isinstance(value, Mapping):
        out.add("E-SDR-TYPE", "%s must be an object" % where)
        return {}
    unknown = set(value) - set(keys)
    missing = set(keys) - set(value)
    if unknown:
        out.add("E-SDR-UNKNOWN-KEY", "%s has unknown keys %s" % (where, sorted(unknown)))
    if missing:
        out.add("E-SDR-MISSING-KEY", "%s is missing %s" % (where, sorted(missing)))
    return dict(value)


def _contains_exact(haystack: str, needle: str) -> bool:
    return bool(needle) and needle in haystack


def _mentions(corpus: Sequence[str], item: str) -> bool:
    key = _identity_key(item)
    return any(key in _identity_key(text) for text in corpus)


def normalize_sdr(raw: Any) -> Tuple[Dict[str, Any], List[str]]:
    """Type-check and normalize a model-proposed SDR. Returns (document, defects)."""
    out = _Collector()
    keys = list(sdr_wire_schema()["properties"])
    if isinstance(raw, Mapping) and "tradeoffs" not in raw:
        keys.remove("tradeoffs")
    top = _obj(raw, "sdr", keys, out)
    doc: Dict[str, Any] = {"title": _text(top.get("title", ""), "sdr.title", out)}

    sections: List[Dict[str, Any]] = []
    for i, item in enumerate(_list(top.get("sections", []), "sdr.sections", out)):
        where = "sdr.sections[%d]" % i
        sec = _obj(item, where, ("key", "status", "items", "reason"), out)
        key, status = sec.get("key"), sec.get("status")
        if key not in SECTION_KEYS:
            out.add("E-SDR-ENUM", "%s.key %r is not a section key" % (where, key))
        if status not in SECTION_STATUSES:
            out.add("E-SDR-ENUM", "%s.status %r is invalid" % (where, status))
        sections.append({
            "key": key, "status": status,
            "items": [_text(x, "%s.items[%d]" % (where, j), out)
                      for j, x in enumerate(_list(sec.get("items", []), where + ".items", out))],
            "reason": _text(sec.get("reason", ""), where + ".reason", out, allow_empty=True),
        })
    doc["sections"] = sections

    def records(name: str, fields: Mapping[str, str]) -> List[Dict[str, Any]]:
        rows = []
        for i, item in enumerate(_list(top.get(name, []), "sdr." + name, out)):
            where = "sdr.%s[%d]" % (name, i)
            rec = _obj(item, where, list(fields), out)
            row: Dict[str, Any] = {}
            for field, kind in fields.items():
                value = rec.get(field)
                if kind == "text":
                    row[field] = _text(value if value is not None else "", "%s.%s" % (where, field), out)
                elif kind == "opt_text":
                    row[field] = _text(value if value is not None else "", "%s.%s" % (where, field), out,
                                       allow_empty=True)
                elif kind == "strings":
                    row[field] = [_text(x, "%s.%s[%d]" % (where, field, j), out)
                                  for j, x in enumerate(_list(value if value is not None else [],
                                                              "%s.%s" % (where, field), out))]
                elif kind == "bool":
                    if not isinstance(value, bool):
                        out.add("E-SDR-TYPE", "%s.%s must be a boolean" % (where, field))
                    row[field] = bool(value) if isinstance(value, bool) else False
                else:  # enum tuple
                    if value not in kind:
                        out.add("E-SDR-ENUM", "%s.%s %r is invalid" % (where, field, value))
                    row[field] = value
            rows.append(row)
        return rows

    doc["requirements"] = records("requirements", {
        "id": "text", "kind": REQUIREMENT_KINDS, "statement": "text", "priority": PRIORITIES,
        "origin": ORIGINS, "sourceSpan": "opt_text", "assumptionRefs": "strings", "criteria": "strings",
    })
    doc["acceptanceCriteria"] = records("acceptanceCriteria", {
        "id": "text", "predicate": "text", "method": "text", "threshold": "opt_text",
    })
    doc["assumptions"] = records("assumptions", {
        "id": "text", "statement": "text", "reversible": "bool", "reversal": "opt_text", "affects": "strings",
    })
    doc["openQuestions"] = records("openQuestions", {
        "id": "text", "question": "text", "blocking": "bool", "consequence": "opt_text",
    })
    doc["decisions"] = records("decisions", {
        "id": "text", "question": "text", "options": "strings", "status": DECISION_STATUSES,
        "operatorSpan": "opt_text",
    })
    doc["exclusions"] = records("exclusions", {"capability": "text", "reason": "text"})
    doc["tradeoffs"] = records("tradeoffs", {
        "subject": "text", "chosen": "text", "alternatives": "strings", "rationale": "text",
    }) if "tradeoffs" in top else []
    return doc, out.defects


def validate_sdr(
    doc: Mapping[str, Any],
    *,
    original_prompt: str,
    conserved_criteria: Sequence[str] = (),
    conserved_constraints: Sequence[str] = (),
    conserved_inputs: Sequence[str] = (),
) -> SDRValidation:
    """Deterministic admission of a normalized SDR. Pure function."""
    out = _Collector()
    blockers: List[str] = []

    # Sections: each key exactly once, populated with content or reasoned.
    seen: Dict[str, int] = {}
    for sec in doc.get("sections", []):
        seen[sec["key"]] = seen.get(sec["key"], 0) + 1
        if sec["status"] == "populated":
            real = [x for x in sec["items"] if x and not _PLACEHOLDER.match(x)]
            if not real:
                out.add("E-SDR-SECTION-EMPTY", "section %r is marked populated but has no content" % sec["key"])
        elif sec["status"] in ("not_applicable", "blocked"):
            if not sec["reason"] or _PLACEHOLDER.match(sec["reason"]):
                out.add("E-SDR-SECTION-REASON", "section %r is %s without a reason" % (sec["key"], sec["status"]))
            if sec["status"] == "blocked":
                blockers.append("SDR section %r blocked: %s" % (sec["key"], sec["reason"]))
    for key in SECTION_KEYS:
        if seen.get(key, 0) != 1:
            out.add("E-SDR-SECTION-COUNT", "section %r must appear exactly once (found %d)" % (key, seen.get(key, 0)))

    # Identifiers: well-formed, prefixed by kind, unique across the document.
    ids: Dict[str, str] = {}

    def register(identifier: str, prefixes: Tuple[str, ...], where: str) -> None:
        if not _ID.match(identifier) or identifier.split("-", 1)[0] not in prefixes:
            out.add("E-SDR-ID", "%s id %r must match %s-<n>" % (where, identifier, "/".join(prefixes)))
        if identifier in ids:
            out.add("E-SDR-ID-DUPLICATE", "id %r is used by %s and %s" % (identifier, ids[identifier], where))
        ids[identifier] = where

    requirements = list(doc.get("requirements", []))
    criteria = list(doc.get("acceptanceCriteria", []))
    assumptions = list(doc.get("assumptions", []))
    for req in requirements:
        register(req["id"], ("FR",) if req["kind"] == "functional" else ("NFR",), "requirement")
    for ac in criteria:
        register(ac["id"], ("AC",), "acceptance criterion")
    for asm in assumptions:
        register(asm["id"], ("ASM",), "assumption")
    for q in doc.get("openQuestions", []):
        register(q["id"], ("Q",), "question")
    for dec in doc.get("decisions", []):
        register(dec["id"], ("DEC",), "decision")

    if not any(req["kind"] == "functional" for req in requirements):
        out.add("E-SDR-NO-REQUIREMENTS", "an SDR needs at least one functional requirement")

    # Template detection: placeholders and copy-pasted statements.
    statements: Dict[str, str] = {}
    for req in requirements:
        if _PLACEHOLDER.match(req["statement"] or ""):
            out.add("E-SDR-PLACEHOLDER", "requirement %s statement is a placeholder" % req["id"])
        key = _identity_key(req["statement"])
        if key and key in statements:
            out.add("E-SDR-DUPLICATE-STATEMENT", "requirements %s and %s are identical" % (statements[key], req["id"]))
        statements[key] = req["id"]
    for ac in criteria:
        if _PLACEHOLDER.match(ac["predicate"] or ""):
            out.add("E-SDR-PLACEHOLDER", "criterion %s predicate is a placeholder" % ac["id"])

    # Traceability, both directions.
    criterion_ids = {ac["id"] for ac in criteria}
    assumption_ids = {asm["id"] for asm in assumptions}
    owned: set[str] = set()
    for req in requirements:
        if not req["criteria"]:
            out.add("E-SDR-TRACE", "requirement %s names no acceptance criterion" % req["id"])
        for ref in req["criteria"]:
            if ref not in criterion_ids:
                out.add("E-SDR-TRACE", "requirement %s references unknown criterion %r" % (req["id"], ref))
            owned.add(ref)
        if req["origin"] == "operator":
            # Exact operator quote: the model cannot attribute unstated intent.
            if not _contains_exact(original_prompt, req["sourceSpan"]):
                out.add("E-SDR-SOURCE-SPAN",
                        "requirement %s claims operator origin but sourceSpan is not an exact quote "
                        "of the operator prompt" % req["id"])
        if req["origin"] == "assumption":
            if not req["assumptionRefs"]:
                out.add("E-SDR-ASSUMPTION-REF", "requirement %s has assumption origin without assumptionRefs" % req["id"])
            for ref in req["assumptionRefs"]:
                if ref not in assumption_ids:
                    out.add("E-SDR-ASSUMPTION-REF", "requirement %s references unknown assumption %r" % (req["id"], ref))
    for ac in criteria:
        if ac["id"] not in owned:
            out.add("E-SDR-TRACE", "criterion %s is not owned by any requirement" % ac["id"])
    for asm in assumptions:
        for ref in asm["affects"]:
            if ref not in ids:
                out.add("E-SDR-ASSUMPTION-REF", "assumption %s affects unknown id %r" % (asm["id"], ref))
        if not asm["reversible"]:
            blockers.append("Irreversible assumption %s needs operator confirmation: %s" % (asm["id"], asm["statement"]))

    # Decisions and questions.
    for dec in doc.get("decisions", []):
        if dec["status"] == "operator_decided":
            if not _contains_exact(original_prompt, dec["operatorSpan"]):
                out.add("E-SDR-DECISION-SPAN",
                        "decision %s is marked operator_decided without an exact operator quote" % dec["id"])
        else:
            blockers.append("Decision %s is %s: %s" % (dec["id"], dec["status"], dec["question"]))
    for q in doc.get("openQuestions", []):
        if q["blocking"]:
            blockers.append("Blocking question %s: %s" % (q["id"], q["question"]))

    # QUAD Dogfood R2: scope-widening capabilities (closed vocabulary, polarity
    # aware) must be affirmed by the operator's own words. A requirement that
    # merely quotes an unrelated operator span does not make them supported;
    # one the operator prohibited is a contradiction and is inadmissible.
    scope = OperatorScope.from_corpus(original_prompt)
    scoped = [("requirement", r["id"], r["statement"]) for r in requirements]
    scoped += [("acceptance criterion", ac["id"], ac["predicate"]) for ac in criteria]
    for where, ident, text in scoped:
        for capability, kind in scope.check(text):
            if kind == "contradicts":
                out.add("E-SDR-SCOPE-CONTRADICTS-OPERATOR",
                        "%s %s adds %s, which the operator's own words rule out: %r" % (where, ident, capability, text))
            else:
                blockers.append("[B-SDR-SCOPE-UNSUPPORTED] %s %s adds %s, which the operator never asked for; "
                                "remove it or ask the operator: %r" % (where, ident, capability, text))

    # Conservation of upstream contract into the SDR (IC-06, IC-08).
    corpus: List[str] = []
    for sec in doc.get("sections", []):
        corpus.extend(sec["items"])
    for req in requirements:
        corpus.append(req["statement"])
    for ac in criteria:
        corpus.extend((ac["predicate"], ac["threshold"]))
    excluded = [ex["capability"] for ex in doc.get("exclusions", [])]
    for label, items in (("criterion", conserved_criteria), ("constraint", conserved_constraints),
                         ("input", conserved_inputs)):
        for item in items:
            carried = _mentions(corpus, item)
            if not (carried or _mentions(excluded, item)):
                out.add("E-SDR-CONSERVATION",
                        "upstream %s not carried into the SDR or excluded with a reason: %r" % (label, item))
            elif label == "constraint" and not carried:
                # Council P1-4: an upstream constraint is mandatory intent. Moving it
                # to exclusions drops it; the SDR is kept (partial) but not approvable
                # until the operator decides. Criteria/inputs keep IC-06 behaviour.
                blockers.append("Mandatory upstream constraint moved to exclusions (operator must decide): %r"
                                % item)

    return SDRValidation(defects=tuple(out.defects), blockers=tuple(blockers))


def _bullets(items: Sequence[str]) -> List[str]:
    return ["- " + item for item in items]


_SECTION_TITLES = {
    "purpose": "Purpose, outcomes and non-goals",
    "stakeholders": "Stakeholders, roles and environments",
    "architecture": "Architecture and alternatives",
    "data": "Data and entities",
    "integrations": "Integration contracts",
    "operations": "Failure model and operations",
    "verification": "Verification plan",
    "risks": "Risks and contradictions",
}


def render_sdr_markdown(doc: Mapping[str, Any], validation: SDRValidation, *, original_prompt: str) -> str:
    """Deterministic Markdown projection of a normalized SDR."""
    lines = ["# " + (doc.get("title") or "Software Design Requirements"), ""]
    lines += ["Status: **%s** (schema %s). Planned tests are plans, not results; nothing here "
              "certifies code, tests, or approval." % (validation.status.upper(), SDR_SCHEMA_VERSION), ""]
    lines += ["## Source of intent (operator, verbatim)", "", "> " + original_prompt.replace("\n", "\n> "), ""]
    by_key = {sec["key"]: sec for sec in doc.get("sections", [])}
    for n, key in enumerate(SECTION_KEYS, 1):
        sec = by_key.get(key)
        lines.append("## %d. %s" % (n, _SECTION_TITLES[key]))
        lines.append("")
        if sec is None:
            lines += ["_Missing._", ""]
        elif sec["status"] == "populated":
            lines += _bullets(sec["items"]) + [""]
        else:
            lines += ["_%s:_ %s" % (sec["status"].replace("_", " ").upper(), sec["reason"]), ""]
            if sec["items"]:
                lines += _bullets(sec["items"]) + [""]
    lines += ["## Requirements", "", "| ID | Priority | Statement | Origin | Criteria |", "|---|---|---|---|---|"]
    for req in doc.get("requirements", []):
        origin = req["origin"]
        if origin == "operator":
            origin += ': "%s"' % req["sourceSpan"]
        elif origin == "assumption":
            origin += " (%s)" % ", ".join(req["assumptionRefs"])
        lines.append("| %s | %s | %s | %s | %s |" % (
            req["id"], req["priority"], req["statement"].replace("|", "\\|"),
            origin.replace("|", "\\|"), ", ".join(req["criteria"])))
    lines += ["", "## Acceptance criteria", "", "| ID | Observable predicate | Method | Threshold |", "|---|---|---|---|"]
    for ac in doc.get("acceptanceCriteria", []):
        lines.append("| %s | %s | %s | %s |" % (
            ac["id"], ac["predicate"].replace("|", "\\|"), ac["method"].replace("|", "\\|"),
            (ac["threshold"] or "unspecified").replace("|", "\\|")))
    for title, rows, fmt in (
        ("Assumptions", doc.get("assumptions", []),
         lambda a: "%s: %s (reversible: %s; reversal: %s; affects: %s)" % (
             a["id"], a["statement"], "yes" if a["reversible"] else "NO", a["reversal"] or "unspecified",
             ", ".join(a["affects"]) or "none")),
        ("Open questions", doc.get("openQuestions", []),
         lambda q: "%s%s: %s%s" % (q["id"], " (BLOCKING)" if q["blocking"] else "", q["question"],
                                   (" Consequence: " + q["consequence"]) if q["consequence"] else "")),
        ("Decisions", doc.get("decisions", []),
         lambda d: "%s [%s]: %s Options: %s%s" % (
             d["id"], d["status"], d["question"], "; ".join(d["options"]) or "none",
             (' Operator: "%s"' % d["operatorSpan"]) if d["operatorSpan"] else "")),
        ("Exclusions", doc.get("exclusions", []), lambda e: "%s: %s" % (e["capability"], e["reason"])),
        ("Tradeoffs", doc.get("tradeoffs", []), lambda t: "%s: chose %s over %s. %s" % (
            t["subject"], t["chosen"], "; ".join(t["alternatives"]) or "nothing", t["rationale"])),
    ):
        lines += ["", "## " + title, ""]
        lines += _bullets([fmt(row) for row in rows]) if rows else ["_None._"]
    if validation.blockers or validation.defects:
        lines += ["", "## Validation", ""]
        lines += _bullets([*validation.defects, *validation.blockers])
    return "\n".join(lines) + "\n"


def build_artifact(
    raw: Any,
    *,
    original_prompt: str,
    conserved_criteria: Sequence[str] = (),
    conserved_constraints: Sequence[str] = (),
    conserved_inputs: Sequence[str] = (),
    extra_defects: Sequence[str] = (),
    extra_blockers: Sequence[str] = (),
) -> Tuple[Dict[str, Any], SDRValidation]:
    """Normalize, validate and project an SDR into the durable artifact shape."""
    if raw is None:
        validation = SDRValidation(
            defects=("[E-SDR-MISSING] SIGMA returned no SDR; a software-design route requires one",),
            blockers=(),
        )
        return {
            "kind": SDR_KIND, "schemaVersion": SDR_SCHEMA_VERSION, "status": validation.status,
            "document": None, "markdown": "", "documentDigest": "", "markdownDigest": "",
            "defects": list(validation.defects), "blockers": [],
        }, validation
    doc, type_defects = normalize_sdr(raw)
    semantic = validate_sdr(
        doc, original_prompt=original_prompt, conserved_criteria=conserved_criteria,
        conserved_constraints=conserved_constraints, conserved_inputs=conserved_inputs,
    )
    validation = SDRValidation(
        defects=tuple([*type_defects, *semantic.defects, *extra_defects]),
        blockers=tuple([*semantic.blockers, *extra_blockers]),
    )
    markdown = render_sdr_markdown(doc, validation, original_prompt=original_prompt)
    return {
        "kind": SDR_KIND,
        "schemaVersion": SDR_SCHEMA_VERSION,
        "status": validation.status,
        "document": doc,
        "markdown": markdown,
        "documentDigest": digest(json.loads(json.dumps(doc, sort_keys=True))),
        "markdownDigest": digest(markdown),
        "defects": list(validation.defects),
        "blockers": list(validation.blockers),
    }, validation


def sdr_strings(doc: Optional[Mapping[str, Any]]) -> List[Tuple[str, str]]:
    """(field, text) pairs for lexical admission checks over the whole SDR."""
    if not doc:
        return []
    pairs: List[Tuple[str, str]] = [("sdr.title", doc.get("title", ""))]
    for sec in doc.get("sections", []):
        pairs += [("sdr.sections.%s" % sec["key"], x) for x in sec["items"]]
    for req in doc.get("requirements", []):
        pairs.append(("sdr.requirements.%s" % req["id"], req["statement"]))
    for ac in doc.get("acceptanceCriteria", []):
        pairs.append(("sdr.acceptanceCriteria.%s" % ac["id"], ac["predicate"]))
    for asm in doc.get("assumptions", []):
        pairs.append(("sdr.assumptions.%s" % asm["id"], asm["statement"]))
    return pairs
