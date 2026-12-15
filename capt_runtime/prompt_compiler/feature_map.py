"""Human feature map: a read-only projection of a governed PromptProposal.

``build_proposal_feature_map`` turns what RuntimeService already persisted
(operator prompt, recorded answers, the capt.passes/1 session and lineage, the
admitted SDR) plus an optional pinned repository snapshot into a
capt.featuremap/1 document typed by the capt.evidence/1 ontology.

It makes no model call, writes nothing, and changes no proposal state. The map
is advisory (``authoritative: false``): it shows, per stage, what is observed,
what is only inferred, and what is missing. Nothing in it is ``verified``,
because the compiler never runs a verification; a passed execution receipt is
the only thing that may upgrade an obligation.

A missing element is recorded as a META gap, never filled in. Normal-mode
proposals get OMNI/META only: FORGE/SIGMA never ran for them by policy.
"""
from __future__ import annotations

import re
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

from ..contracts import digest
from .evidence_ontology import (
    FEATURE_MAP_SCHEMA, ONTOLOGY_VERSION, count_by, is_plan_statement, node, validate_feature_map,
)

MAP_GENERATOR_VERSION = "1.0.0"

# Labelled lines a stage may use inside SDR section items. Unlabelled text is
# never guessed into a trigger, precondition or failure mode.
_LABEL = re.compile(r"^\s*(actor|journey|trigger|precondition|requires|failure|surface|run|verify)\s*:\s*(.+)$", re.I)
_RECOVERY = re.compile(r"\s*(?:;|->|→|\bthen\b)?\s*recovery\s*:\s*", re.I)
_BACKTICK = re.compile(r"`([^`\n]{1,400})`")
_PATH_TOKEN = re.compile(r"(?<![\w/.-])((?:[\w.-]+/)*[\w.-]+\.[A-Za-z0-9]{1,8}|(?:[\w.-]+/)+[\w.-]*)(?=$|[\s,;:)\]'\"`]|\.(?:\s|$))")
_RUNNERS = (
    ("python", "-m", "pytest"), ("python3", "-m", "pytest"), ("pytest",), ("swift", "test"),
    ("npm", "test"), ("npm", "run"), ("pnpm", "test"), ("yarn", "test"), ("go", "test"),
    ("cargo", "test"), ("make",), ("bash",), ("sh",),
)


def _norm(text: str) -> str:
    return " ".join(str(text).split()).casefold()


def _contains(haystack: str, needle: str) -> bool:
    return bool(needle.strip()) and _norm(needle) in _norm(haystack)


def _last_lineage(session: Mapping[str, Any], stage: str) -> Optional[Mapping[str, Any]]:
    for entry in reversed(session.get("lineage") or []):
        if entry.get("stage") == stage:
            return entry
    return None


def _sdr_items(doc: Mapping[str, Any]) -> List[Tuple[str, str]]:
    """(section key, item) for every populated section item, in document order."""
    out: List[Tuple[str, str]] = []
    for section in doc.get("sections") or []:
        if section.get("status") == "populated":
            out.extend((str(section.get("key")), str(item)) for item in section.get("items") or [])
    return out


def _runner(command: str) -> bool:
    words = command.split()
    return any(tuple(words[:len(r)]) == r for r in _RUNNERS)


def _paths_in(text: str, known: Mapping[str, str]) -> List[str]:
    found = []
    for match in _PATH_TOKEN.finditer(text or ""):
        token = match.group(1).rstrip("/.").split("::")[0]
        if token in known and token not in found:
            found.append(token)
        elif token.endswith("/") is False and any(p.startswith(token.rstrip("/") + "/") for p in known):
            if token not in found:
                found.append(token)
    return found


class _Builder:
    def __init__(self) -> None:
        self.nodes: List[Dict[str, Any]] = []
        self.counters: Dict[str, int] = {}
        self.ids: set = set()

    def next_id(self, prefix: str, suffix: Optional[str] = None) -> str:
        if suffix:
            candidate = "%s-%s" % (prefix, re.sub(r"[^A-Za-z0-9._-]", "-", suffix)[:60])
            if candidate not in self.ids:
                return candidate
        self.counters[prefix] = self.counters.get(prefix, 0) + 1
        return "%s-%d" % (prefix, self.counters[prefix])

    def add(self, kind: str, prefix: str, statement: str, epistemic: str, *, suffix: Optional[str] = None,
            sources: Sequence[str] = (), **fields: Any) -> str:
        nid = self.next_id(prefix, suffix)
        self.ids.add(nid)
        self.nodes.append(node(kind, nid, statement[:2048], epistemic, sources=sources, **fields))
        return nid

    def gap(self, statement: str, *, about: Sequence[str] = (), code: str) -> str:
        # A gap is the map's own finding about what is missing: inferred.
        # Stable id from the gap code (+ the node it is about), never a counter, when unique.
        suffix = code[len("GAP-"):] + ("-" + about[0] if about else "")
        return self.add("gap", "GAP", statement, "inferred", suffix=suffix, links=list(about), code=code)


def build_proposal_feature_map(
    proposal: Mapping[str, Any],
    *,
    snapshot: Any = None,
    snapshot_error: str = "",
) -> Dict[str, Any]:
    """Project one persisted PromptProposal into a capt.featuremap/1 document."""
    session = proposal.get("compilerSession")
    if not isinstance(session, Mapping):
        raise ValueError("FEATURE_MAP_REQUIRES_GOVERNED_PROPOSAL")
    original = str(proposal.get("originalPrompt") or "")
    answers = [a for a in session.get("answers") or [] if isinstance(a, Mapping)]
    artifact = proposal.get("artifact") if isinstance(proposal.get("artifact"), Mapping) else None
    doc = artifact.get("document") if artifact and isinstance(artifact.get("document"), Mapping) else None
    software = bool((session.get("software") or {}).get("requested"))
    b = _Builder()

    # -- sources ---------------------------------------------------------
    src_op = b.add("source", "SRC", "Operator prompt (revision %s)." % proposal.get("revision"), "observed",
                   suffix="OP", origin="operator_prompt", digest=digest(original))
    src_answers: Dict[str, str] = {}
    for answer in answers:
        qid = str(answer.get("questionId") or "")
        src_answers[qid] = b.add("source", "SRC", str(answer.get("answer") or ""), "observed",
                                 suffix="ANS-" + qid, origin="operator_answer", questionId=qid,
                                 provenance={k: answer.get(k) for k in ("actorId", "actorKind", "commandId", "at")
                                             if k in answer})
    stage_src: Dict[str, str] = {}
    for stage in ("OMNI", "META", "FORGE", "SIGMA"):
        entry = _last_lineage(session, stage)
        if entry is not None:
            stage_src[stage] = b.add("source", "SRC", "Latest %s output (pass %s, %s)." % (
                stage, entry.get("passNo"), entry.get("step")), "inferred", suffix=stage, origin="model_stage",
                digest=entry.get("outputDigest"), lineageSeq=entry.get("seq"))
    src_sdr = None
    if doc is not None:
        src_sdr = b.add("source", "SRC", "Admitted SDR %s (%s)." % (doc.get("title") or "", artifact.get("status")),
                        "inferred", suffix="SDR", origin="document", digest=artifact.get("documentDigest"))
    repo_files: Dict[str, str] = {}
    compiled_against = next((e.get("evidenceDigest") for e in reversed(session.get("lineage") or [])
                             if e.get("evidenceDigest")), "")
    if snapshot is not None:
        repo_files = {f["path"]: f["sha256"] for f in snapshot.scan.files}
    repo_src: Dict[str, str] = {}

    def repo_source(path: str) -> str:
        if path not in repo_src:
            sha = repo_files.get(path)
            repo_src[path] = b.add("source", "SRC", "Repository path %s." % path, "observed",
                                   suffix="REPO-%d" % (len(repo_src) + 1), origin="repository_file",
                                   path=path, sha256=sha or "", directory=sha is None)
        return repo_src[path]

    answer_text = {str(a.get("questionId") or ""): str(a.get("answer") or "") for a in answers}

    def operator_sourced(text: str) -> List[str]:
        refs = [src_op] if _contains(original, text) else []
        refs += [src for qid, src in src_answers.items() if _contains(answer_text.get(qid, ""), text)]
        return refs

    # -- OMNI ------------------------------------------------------------
    goals = [b.add("goal", "GOAL", original.strip() or "(empty prompt)", "observed", suffix="OP", sources=[src_op])]
    intent = (session.get("intent") or {}).get("artifact") or {}
    if intent.get("outcome") and not _contains(original, str(intent["outcome"])):
        goals.append(b.add("goal", "GOAL", str(intent["outcome"]), "inferred", sources=[stage_src.get("OMNI", src_op)]
                           if "OMNI" in stage_src else []))
    labelled = [(key, m.group(1).lower(), m.group(2).strip()) for key, item in (_sdr_items(doc) if doc else [])
                for m in [_LABEL.match(item)] if m]
    actors = []
    for key, item in (_sdr_items(doc) if doc else []):
        if key == "stakeholders" and not _LABEL.match(item):
            actors.append(b.add("actor", "ACT", item, "inferred", sources=[src_sdr] if src_sdr else []))
    actors += [b.add("actor", "ACT", text, "inferred", sources=[src_sdr]) for _k, label, text in labelled
               if label == "actor"]
    journeys = []
    for criterion in (session.get("conservation") or {}).get("criteria") or []:
        refs = operator_sourced(criterion)
        journeys.append(b.add("journey", "JRN", criterion, "observed" if refs else "inferred",
                              sources=refs or ([stage_src["OMNI"]] if "OMNI" in stage_src else [])))
    journeys += [b.add("journey", "JRN", text, "inferred", sources=[src_sdr]) for _k, label, text in labelled
                 if label == "journey"]
    if not actors:
        b.gap("No actor is stated: who uses this feature is unknown.", code="GAP-NO-ACTOR")
    if not journeys:
        b.gap("No user journey or success criterion is stated.", code="GAP-NO-JOURNEY")

    # -- META ------------------------------------------------------------
    for q in session.get("questions") or []:
        qid = str(q.get("id"))
        b.add("operator_unknown", "UNK", str(q.get("question") or ""), "inferred", suffix=qid,
              sources=[s for s in ([stage_src.get("META")] if "META" in stage_src else []) + (
                  [src_answers[qid]] if qid in src_answers else []) if s],
              questionId=qid, status=q.get("status"), resolvedBy=src_answers.get(qid),
              **{"pass": q.get("pass")})
    if doc is not None:
        for oq in doc.get("openQuestions") or []:
            if oq.get("blocking"):
                b.add("operator_unknown", "UNK", str(oq.get("question") or ""), "inferred",
                      suffix="SDR-" + str(oq.get("id")), sources=[src_sdr], questionId=str(oq.get("id")),
                      status="open")
    for entry in session.get("lineage") or []:
        for f in entry.get("findings") or []:
            if f.get("kind") == "conflict":
                b.add("contradiction", "CON", str(f.get("detail") or f.get("question") or "conflict"), "inferred",
                      suffix="%s-%s-%s" % (entry.get("stage"), entry.get("passNo"), f.get("id")),
                      sources=[stage_src[entry["stage"]]] if entry.get("stage") in stage_src else [],
                      severity=f.get("severity"), target=f.get("target"),
                      resolution="operator" if f.get("needsOperator") else "stage")
    sdr_text = " \n".join(t for _k, t in (_sdr_items(doc) if doc else [])) if doc else ""
    if doc is not None:
        sdr_text += " \n" + " \n".join(str(r.get("statement")) for r in doc.get("requirements") or [])
        sdr_text += " \n" + " \n".join("%s %s %s" % (a.get("predicate"), a.get("method"), a.get("threshold"))
                                       for a in doc.get("acceptanceCriteria") or [])
        for jid in journeys:
            jtext = next(n["statement"] for n in b.nodes if n["id"] == jid)
            if _contains(sdr_text, jtext):
                b.add("coverage", "COV", "%s is carried into the SDR." % jid, "inferred", suffix=jid,
                      links=[jid], sources=[src_sdr])
            else:
                b.gap("%s is not carried into the SDR." % jid, about=[jid], code="GAP-JOURNEY-UNCOVERED")

    # -- FORGE / SIGMA (software-development proposals only) -------------
    if not software:
        b.gap("Normal-mode proposal: the engineering phase (FORGE/SIGMA) is not available by policy.",
              code="GAP-NORMAL-MODE")
    elif doc is None:
        b.gap("No admitted SDR yet (status %s): FORGE/SIGMA evidence is not available." % (
            proposal.get("compilationStatus") or "unknown"), code="GAP-NO-SDR")
    if snapshot is None and software:
        b.gap("Repository not observed: %s" % (snapshot_error or "no snapshot"), code="GAP-REPO-UNOBSERVED")
    elif snapshot is not None and compiled_against and snapshot.digest != compiled_against:
        b.gap("Repository changed since compilation (compiled against %s, now %s)." % (
            compiled_against[:19], snapshot.digest[:19]), code="GAP-REPO-STALE")

    verifications: List[Tuple[str, str]] = []
    if doc is not None:
        surfaces = []
        for key, item in _sdr_items(doc):
            if key == "architecture" and not _LABEL.match(item):
                surfaces.append(b.add("surface", "SURF", item, "inferred", sources=[src_sdr]))
        for _k, label, text in labelled:
            if label == "surface":
                surfaces.append(b.add("surface", "SURF", text, "inferred", sources=[src_sdr]))
        for path in _paths_in(sdr_text, repo_files):
            surfaces.append(b.add("surface", "SURF", "Repository boundary %s." % path, "observed",
                                  suffix="REPO-" + path, sources=[repo_source(path)], path=path))
        if not any(n.get("path") for n in b.nodes if n["kind"] == "surface"):
            b.gap("No surface in the SDR names an existing repository path.", code="GAP-NO-OBSERVED-SURFACE")
        for _k, label, text in labelled:
            if label == "trigger":
                b.add("trigger", "TRG", text, "inferred", sources=[src_sdr])
            elif label in ("precondition", "requires"):
                b.add("precondition", "PRE", text, "inferred", sources=[src_sdr])
            elif label == "failure":
                parts = _RECOVERY.split(text, maxsplit=1)
                b.add("failure", "FAIL", parts[0].strip(" ;"), "inferred", sources=[src_sdr],
                      recovery=(parts[1].strip() if len(parts) > 1 else ""))
        for kind, code in (("trigger", "GAP-NO-TRIGGER"), ("precondition", "GAP-NO-PRECONDITION"),
                           ("failure", "GAP-NO-FAILURE-MODE")):
            if not any(n["kind"] == kind for n in b.nodes):
                b.gap("The SDR states no %s (label a line '%s: …')." % (kind.replace("_", " "), kind.title()),
                      code=code)
        failures_without_recovery = [n for n in b.nodes if n["kind"] == "failure" and not n.get("recovery")]
        for n in failures_without_recovery:
            n["recovery"] = "none stated"
            b.gap("%s has no recovery." % n["id"], about=[n["id"]], code="GAP-NO-RECOVERY")

        candidates: List[Tuple[str, str]] = []
        for key, item in _sdr_items(doc):
            if key == "verification":
                candidates.append((item, item))
        for ac in doc.get("acceptanceCriteria") or []:
            candidates.append(("%s: %s" % (ac.get("id"), ac.get("method")), str(ac.get("method") or "")))
        for statement, text in candidates:
            label = _LABEL.match(text)
            command = ""
            tick = _BACKTICK.search(text)
            if tick:
                command = tick.group(1).strip()
            elif label and label.group(1).lower() in ("run", "verify"):
                command = label.group(2).strip()
            paths = _paths_in(command, repo_files) if command else []
            runnable = bool(command) and _runner(command)
            vid = b.add("verification", "VER", statement, "inferred",
                        sources=[src_sdr] + [repo_source(p) for p in paths],
                        state="runnable" if runnable else "declared", command=command,
                        commandPathsObserved=paths)
            verifications.append((vid, statement))

        for req in doc.get("requirements") or []:
            rid = str(req.get("id"))
            refs = [src_op] if req.get("origin") == "operator" and _contains(original, str(req.get("sourceSpan") or "")) else []
            b.add("trace", "TRC", "%s traces to its acceptance criteria and goal." % rid,
                  "observed" if refs else "inferred", suffix=rid, sources=refs or [src_sdr],
                  subject=str(req.get("statement") or ""), requirementId=rid,
                  criteria=list(req.get("criteria") or []), links=goals[:1] + [
                      j for j in journeys if _contains(str(req.get("statement")), next(
                          n["statement"] for n in b.nodes if n["id"] == j))])
        for ac in doc.get("acceptanceCriteria") or []:
            aid = str(ac.get("id"))
            linked = [vid for vid, text in verifications if aid in text.split(":")[0].split() or
                      _contains(text, str(ac.get("predicate") or "")) or text.startswith(aid + ":")]
            runnable = [v for v in linked if next(n for n in b.nodes if n["id"] == v)["state"] == "runnable"]
            gaps = []
            if not runnable:
                gaps.append(b.gap("%s has no runnable verification; it can only be checked by hand." % aid,
                                  code="GAP-NO-RUNNABLE-VERIFICATION"))
            b.add("obligation", "OBL", "Evidence that %s holds: %s (%s)." % (
                aid, ac.get("method"), ac.get("threshold")), "inferred", suffix=aid, sources=[src_sdr],
                subject=str(ac.get("predicate") or ""), criterionId=aid, state="unmet",
                satisfiedBy=linked, gaps=gaps,
                requires="A passing execution receipt bound to sdrDigest %s." % (
                    str(artifact.get("documentDigest") or "")[:19]))

    nodes = b.nodes
    findings = ["[E-MAP-PLAN-AS-PASS] %s: %r" % (n["id"], n.get("subject")) for n in nodes
                if n["kind"] in ("trace", "obligation") and is_plan_statement(str(n.get("subject") or ""))]
    body = {
        "schema": FEATURE_MAP_SCHEMA,
        "ontology": ONTOLOGY_VERSION,
        "generator": "capt.prompt_compiler.feature_map/" + MAP_GENERATOR_VERSION,
        "authoritative": False,
        "feature": {
            "title": str((doc or {}).get("title") or original.strip()[:120]),
            "proposalId": proposal.get("proposalId"),
            "revision": proposal.get("revision"),
            "mode": proposal.get("mode"),
            "compilationStatus": proposal.get("compilationStatus"),
            "sdrDigest": (artifact or {}).get("documentDigest"),
            "passes": {k: (session.get(k) or {}).get("passesCompleted", 0) for k in ("intent", "forge", "sigma")},
        },
        "repository": {
            "observed": snapshot is not None,
            "snapshotDigest": getattr(snapshot, "digest", None),
            "compiledAgainst": compiled_against or None,
            "truncated": getattr(snapshot, "truncated", None),
            "error": snapshot_error or None,
        },
        "nodes": nodes,
    }
    body["defects"] = validate_feature_map(body)
    body["findings"] = findings
    body["summary"] = {"byKind": count_by(nodes, "kind"), "byEpistemic": count_by(nodes, "epistemic"),
                       "gaps": sum(1 for n in nodes if n["kind"] == "gap")}
    body["mapDigest"] = digest({k: body[k] for k in ("schema", "ontology", "feature", "repository", "nodes")})
    return body


_SECTIONS = (
    ("OMNI", ("goal", "actor", "journey")),
    ("META", ("coverage", "gap", "contradiction", "operator_unknown")),
    ("FORGE", ("surface", "trigger", "precondition", "failure", "verification")),
    ("SIGMA", ("trace", "obligation")),
)


def _cell(text: Any) -> str:
    return str(text if text is not None else "").replace("|", "\\|").replace("\n", " ")


def render_feature_map_markdown(fmap: Mapping[str, Any]) -> str:
    """Pure projection of the map. Contains nothing the map does not."""
    feature = fmap.get("feature") or {}
    repo = fmap.get("repository") or {}
    nodes = list(fmap.get("nodes") or [])
    by_epistemic: Dict[str, int] = {}
    for n in nodes:
        by_epistemic[str(n.get("epistemic"))] = by_epistemic.get(str(n.get("epistemic")), 0) + 1
    lines = [
        "# Feature map: %s" % _cell(feature.get("title")),
        "",
        "`%s` · ontology `%s` · advisory, not authoritative%s" % (
            fmap.get("schema"), fmap.get("ontology"),
            " · map `%s`" % str(fmap.get("mapDigest"))[:19] if fmap.get("mapDigest") else ""),
        "",
    ]
    if feature.get("proposalId"):
        lines += [
            "Proposal `%s` r%s · mode %s · status %s · passes intent %s/3, FORGE %s/3, SIGMA %s/3" % (
                feature.get("proposalId"), feature.get("revision"), feature.get("mode"),
                feature.get("compilationStatus"), *[(feature.get("passes") or {}).get(k, 0)
                                                     for k in ("intent", "forge", "sigma")]),
            "",
            "Repository: %s" % ("observed, snapshot `%s`" % str(repo.get("snapshotDigest") or "")[:19]
                                if repo.get("observed") else "not observed (%s)" % _cell(repo.get("error") or "none")),
            "",
        ]
    else:
        lines += ["Map version %s · owner %s" % (_cell(fmap.get("mapVersion")), _cell(feature.get("owner"))), "",
                  "Scope: %s" % _cell(feature.get("scope")), ""]
    lines.append("Evidence: %s" % ", ".join("%s %d" % kv for kv in sorted(by_epistemic.items())))
    for stage, kinds in _SECTIONS:
        rows = [n for n in nodes if n.get("kind") in kinds]
        if not rows:
            continue
        lines += ["", "## %s" % stage, "", "| ID | kind | evidence | statement | detail |", "|---|---|---|---|---|"]
        for n in rows:
            detail = []
            for key in ("subject", "questionId", "owner", "status", "path", "state", "command", "recovery",
                        "criterionId", "requirementId", "code"):
                if n.get(key) not in (None, "", []):
                    detail.append("%s: %s" % (key, n.get(key)))
            if n.get("satisfiedBy"):
                detail.append("satisfiedBy: " + ", ".join(n["satisfiedBy"]))
            if n.get("links"):
                detail.append("links: " + ", ".join(n["links"]))
            lines.append("| %s | %s | %s | %s | %s |" % (n["id"], n["kind"], n["epistemic"], _cell(n["statement"]),
                                                          _cell("; ".join(str(d) for d in detail))))
    sources = [n for n in nodes if n.get("kind") == "source"]
    lines += ["", "## Sources", "", "| ID | origin | evidence | detail |", "|---|---|---|---|"]
    for n in sources:
        if n.get("path"):
            where = "%s%s%s" % (n["path"], " `%s`" % n["symbol"] if n.get("symbol") else "",
                                " sha256 %s" % str(n["sha256"])[:12] if n.get("sha256") else "")
        else:
            where = n.get("ref") or n.get("questionId") or str(n.get("digest") or "")[:19]
        lines.append("| %s | %s | %s | %s |" % (n["id"], n.get("origin"), n["epistemic"], _cell(where)))
    if fmap.get("defects") or fmap.get("findings"):
        lines += ["", "## Map defects and findings", ""] + ["- " + _cell(d) for d in
                                                             list(fmap.get("defects") or []) +
                                                             list(fmap.get("findings") or [])]
    if by_epistemic.get("verified"):
        lines += ["", "Verified entries carry their execution receipt in the map; everything else is unverified.", ""]
    else:
        lines += ["", "Nothing here is verified: an obligation becomes met only from a passing execution receipt.", ""]
    return "\n".join(lines)
