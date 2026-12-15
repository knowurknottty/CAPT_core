"""capt.evidence/1: a minimal evidence ontology for OMNI / META / FORGE / SIGMA.

A feature map is a set of typed nodes with stable IDs. Every node says which
stage owns it, what it claims, and how much that claim is worth:

* ``observed``  - read deterministically from something CAPT holds: an exact
  span of the operator's prompt, a recorded operator answer, or a repository
  file whose path and sha256 are in a pinned snapshot;
* ``inferred``  - proposed by a model stage or a heuristic and not checked;
* ``verified``  - a runnable verification actually ran and passed, with a
  receipt. The prompt compiler never produces ``verified``: only an executed
  receipt can, so a plan can never be presented as a passed check.

Maps are advisory. ``authoritative`` is always false; approval, execution and
verification authority stay with RuntimeService/HumanApproval. Validation here
is deterministic and model-free.

The per-stage kinds:

  OMNI   goal, actor, journey, source
  META   coverage, gap, contradiction, operator_unknown
  FORGE  surface, trigger, precondition, failure (with recovery), verification
  SIGMA  trace (requirement -> goal/journey/criteria), obligation (criterion ->
         required evidence)
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

ONTOLOGY_VERSION = "capt.evidence/1"
FEATURE_MAP_SCHEMA = "capt.featuremap/1"

EPISTEMIC = ("observed", "inferred", "verified")
STAGES = ("OMNI", "META", "FORGE", "SIGMA")

# kind -> (owning stage, id prefix)
KINDS: Dict[str, Tuple[str, str]] = {
    "goal": ("OMNI", "GOAL"),
    "actor": ("OMNI", "ACT"),
    "journey": ("OMNI", "JRN"),
    "source": ("OMNI", "SRC"),
    "coverage": ("META", "COV"),
    "gap": ("META", "GAP"),
    "contradiction": ("META", "CON"),
    "operator_unknown": ("META", "UNK"),
    "surface": ("FORGE", "SURF"),
    "trigger": ("FORGE", "TRG"),
    "precondition": ("FORGE", "PRE"),
    "failure": ("FORGE", "FAIL"),
    "verification": ("FORGE", "VER"),
    "trace": ("SIGMA", "TRC"),
    "obligation": ("SIGMA", "OBL"),
}
SOURCE_ORIGINS = ("operator_prompt", "operator_answer", "repository_file", "model_stage", "document")
VERIFICATION_STATES = ("declared", "runnable", "verified")
OBLIGATION_STATES = ("unmet", "met")

_ID = re.compile(r"^(?P<prefix>[A-Z]{2,4})-[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_MAX_NODES = 512
_MAX_TEXT = 2048

# A requirement or criterion written as a future work item is a plan, not a
# design decision. SIGMA must not present one as a completed pass.
_PLAN_LEAD = re.compile(
    r"^\s*(?:step\s*\d+\b|phase\s*\d+\b|first\b|then\b|next\b|later\b|"
    r"(?:we|i|the team|someone)\s+(?:will|shall|should|need to|must)\s+"
    r"(?:investigate|research|decide|explore|look|figure|plan|design|determine|evaluate)\b|"
    r"(?:investigate|research|explore|look into|figure out|decide|determine|evaluate|plan|brainstorm)\b|"
    r"to\s*do\b|todo\b)",
    re.I,
)


def is_plan_statement(text: str) -> bool:
    """True when a statement is a work plan step rather than a requirement."""
    return bool(_PLAN_LEAD.match(text or ""))


def node(kind: str, node_id: str, statement: str, epistemic: str, *, sources: Sequence[str] = (),
         **fields: Any) -> Dict[str, Any]:
    stage, _prefix = KINDS[kind]
    out: Dict[str, Any] = {"id": node_id, "kind": kind, "stage": stage, "statement": statement,
                           "epistemic": epistemic, "sources": list(sources)}
    out.update(fields)
    return out


def _refs(value: Any) -> List[str]:
    return [str(v) for v in value] if isinstance(value, (list, tuple)) else []


def validate_feature_map(fmap: Mapping[str, Any]) -> List[str]:
    """Deterministic admission of a feature map. Returns defects (empty = admitted)."""
    defects: List[str] = []

    def bad(code: str, detail: str) -> None:
        defects.append("[%s] %s" % (code, detail))

    if fmap.get("schema") != FEATURE_MAP_SCHEMA:
        bad("E-MAP-SCHEMA", "schema must be %s" % FEATURE_MAP_SCHEMA)
    if fmap.get("ontology") != ONTOLOGY_VERSION:
        bad("E-MAP-ONTOLOGY", "ontology must be %s" % ONTOLOGY_VERSION)
    if fmap.get("authoritative") is not False:
        bad("E-MAP-AUTHORITY", "a feature map is advisory: authoritative must be false")
    nodes = fmap.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        bad("E-MAP-EMPTY", "a feature map needs nodes")
        return defects
    if len(nodes) > _MAX_NODES:
        bad("E-MAP-SIZE", "more than %d nodes" % _MAX_NODES)
    by_id: Dict[str, Mapping[str, Any]] = {}
    for item in nodes:
        if not isinstance(item, Mapping):
            bad("E-MAP-NODE", "node is not an object")
            continue
        nid, kind = str(item.get("id") or ""), str(item.get("kind") or "")
        if kind not in KINDS:
            bad("E-MAP-KIND", "%s: unknown kind %r" % (nid or "?", kind))
            continue
        stage, prefix = KINDS[kind]
        match = _ID.match(nid)
        if not match or match.group("prefix") != prefix:
            bad("E-MAP-ID", "%r is not a stable %s id (%s-…)" % (nid, kind, prefix))
        if nid in by_id:
            bad("E-MAP-DUPLICATE-ID", nid)
        by_id[nid] = item
        if item.get("stage") != stage:
            bad("E-MAP-STAGE", "%s: %s belongs to %s, not %r" % (nid, kind, stage, item.get("stage")))
        statement = item.get("statement")
        if not isinstance(statement, str) or not statement.strip() or len(statement) > _MAX_TEXT:
            bad("E-MAP-STATEMENT", "%s: statement must be 1..%d characters" % (nid, _MAX_TEXT))
        if item.get("epistemic") not in EPISTEMIC:
            bad("E-MAP-EPISTEMIC", "%s: epistemic must be one of %s" % (nid, ", ".join(EPISTEMIC)))
    for nid, item in by_id.items():
        kind = item["kind"]
        sources = _refs(item.get("sources"))
        for ref in sources + _refs(item.get("links")):
            if ref not in by_id:
                bad("E-MAP-DANGLING", "%s references unknown %s" % (nid, ref))
        for ref in sources:
            if ref in by_id and by_id[ref].get("kind") != "source":
                bad("E-MAP-SOURCE-KIND", "%s cites %s, which is not a source" % (nid, ref))
        epistemic = item.get("epistemic")
        if kind == "source":
            if item.get("origin") not in SOURCE_ORIGINS:
                bad("E-MAP-SOURCE-ORIGIN", "%s: origin must be one of %s" % (nid, ", ".join(SOURCE_ORIGINS)))
            if item.get("origin") == "model_stage" and epistemic != "inferred":
                bad("E-MAP-SOURCE-EPISTEMIC", "%s: model output is inferred, never observed" % nid)
            if item.get("origin") == "repository_file" and epistemic == "observed" and not item.get("sha256"):
                bad("E-MAP-SOURCE-PIN", "%s: an observed repository file needs its sha256" % nid)
        elif epistemic == "observed":
            observed_sources = [r for r in sources if r in by_id and by_id[r].get("epistemic") == "observed"
                                and by_id[r].get("origin") != "model_stage"]
            if not observed_sources:
                bad("E-MAP-OBSERVED-UNSOURCED",
                    "%s is marked observed but cites no observed operator or repository source" % nid)
        if epistemic == "verified":
            receipt = item.get("receipt")
            if kind != "verification" and kind != "obligation":
                bad("E-MAP-VERIFIED-KIND", "%s: only verifications and obligations can be verified" % nid)
            if not isinstance(receipt, Mapping) or not receipt.get("digest") or receipt.get("exitCode") != 0:
                bad("E-MAP-VERIFIED-WITHOUT-RECEIPT",
                    "%s is marked verified without a passing execution receipt" % nid)
        if kind == "verification":
            state = item.get("state")
            if state not in VERIFICATION_STATES:
                bad("E-MAP-VERIFICATION-STATE", "%s: state must be one of %s" % (nid, ", ".join(VERIFICATION_STATES)))
            if state in ("runnable", "verified") and not str(item.get("command") or "").strip():
                bad("E-MAP-VERIFICATION-COMMAND", "%s: a runnable verification needs a command" % nid)
            if (state == "verified") != (epistemic == "verified"):
                bad("E-MAP-VERIFICATION-STATE", "%s: state verified and epistemic verified go together" % nid)
        if kind == "failure" and not str(item.get("recovery") or "").strip():
            bad("E-MAP-FAILURE-RECOVERY", "%s: a failure mode needs its recovery (or an explicit 'none')" % nid)
        if kind == "operator_unknown" and not item.get("questionId"):
            bad("E-MAP-UNKNOWN-QUESTION", "%s: an operator-only unknown must name its question id" % nid)
        if kind == "obligation":
            if item.get("state") not in OBLIGATION_STATES:
                bad("E-MAP-OBLIGATION-STATE", "%s: state must be unmet or met" % nid)
            satisfied = [r for r in _refs(item.get("satisfiedBy")) if r in by_id]
            for ref in _refs(item.get("satisfiedBy")):
                if ref not in by_id or by_id[ref].get("kind") != "verification":
                    bad("E-MAP-OBLIGATION-LINK", "%s: satisfiedBy %s is not a verification" % (nid, ref))
            if item.get("state") == "met" and not any(by_id[r].get("epistemic") == "verified" for r in satisfied):
                bad("E-MAP-OBLIGATION-MET-UNVERIFIED", "%s is met without a verified verification" % nid)
            if not satisfied and not _refs(item.get("gaps")):
                bad("E-MAP-OBLIGATION-ORPHAN", "%s has no verification and no recorded gap" % nid)
        if kind in ("trace", "obligation") and is_plan_statement(str(item.get("subject") or "")):
            bad("E-MAP-PLAN-AS-PASS", "%s traces a plan step, not a requirement: %r" % (nid, item.get("subject")))
    return defects


def count_by(nodes: Iterable[Mapping[str, Any]], key: str) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for item in nodes:
        out[str(item.get(key))] = out.get(str(item.get(key)), 0) + 1
    return dict(sorted(out.items()))


def find(nodes: Iterable[Mapping[str, Any]], kind: Optional[str] = None) -> List[Mapping[str, Any]]:
    return [n for n in nodes if kind is None or n.get("kind") == kind]
