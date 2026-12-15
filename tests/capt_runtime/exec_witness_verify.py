"""Independent executor-witness verifier (council P0-3). Standard library only.

Compares what the independent recorder ACTUALLY received against the
authoritative approval and proposal state read back from the ledger. It does
not import CAPT runtime code: canonical JSON and digests are re-implemented
here so a runtime bug cannot vouch for itself.

Checks, reported separately:
  envelope  - recorder file bytes re-hashed == recorder's own index hash
  prompt    - sha256(canonical(approved objective)) == binding.selectedPromptDigest,
              and the objective bytes occur verbatim in the received request
  sdr       - the SDR handoff segment received is byte-identical to the one in
              the approved objective; its "SDR digest:" line == binding.sdrDigest
              == canonical digest of proposal.artifact.document (recomputed);
              every FR/AC id of the document occurs in the received segment
  target    - binding.targetIdentityDigest == canonical digest of proposal.targetIdentity
  revision  - binding.proposalRevision == proposal.revision

    python3 -I tests/capt_runtime/exec_witness_verify.py RECORDER_DIR STATE_JSON [--expect-executions N]
STATE_JSON: {"approvalBinding": {...}, "proposal": {...}, "objective": "..."}
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

BEGIN = "=== CAPT SDR HANDOFF (do not edit) ==="
END = "=== END CAPT SDR HANDOFF ==="


def canonical(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def cdigest(value) -> str:
    return "sha256:" + hashlib.sha256(canonical(value).encode("utf-8")).hexdigest()


def segment(text: str):
    i = text.find(BEGIN)
    if i < 0:
        return None
    j = text.find(END, i)
    return None if j < 0 else text[i:j + len(END)]


def received_text(raw: bytes) -> str:
    body = json.loads(raw)
    parts = []
    for m in body.get("messages", []):
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            parts += [p.get("text", "") for p in c if isinstance(p, dict)]
    return "\n".join(parts)


def load_entries(rec: Path):
    entries = [json.loads(l) for l in (rec / "index.jsonl").read_text().splitlines() if l.strip()] \
        if (rec / "index.jsonl").exists() else []
    kinds = {}
    if (rec / "classes.jsonl").exists():
        for l in (rec / "classes.jsonl").read_text().splitlines():
            if l.strip():
                o = json.loads(l)
                kinds[o["seq"]] = o["kind"]
    for e in entries:
        e["kind"] = kinds.get(e["seq"], "unclassified")
    return entries


def verify(rec: Path, state: dict, expect_executions=None) -> dict:
    report = {"checks": [], "ok": True}

    def check(name, ok, **detail):
        report["checks"].append({"check": name, "ok": bool(ok), **detail})
        report["ok"] = report["ok"] and bool(ok)

    entries = load_entries(rec)
    for e in entries:
        raw = (rec / e["file"]).read_bytes()
        check("envelope-integrity#%d" % e["seq"], hashlib.sha256(raw).hexdigest() == e["sha256"],
              recorderSha256=e["sha256"])
    execs = [e for e in entries if e["kind"] == "execution"]
    report["executionCount"] = len(execs)
    if expect_executions is not None:
        check("execution-count", len(execs) == expect_executions, expected=expect_executions, actual=len(execs))
    if not execs or not state:
        return report
    e = execs[-1]
    raw = (rec / e["file"]).read_bytes()
    text = received_text(raw)
    binding, proposal, objective = state["approvalBinding"], state["proposal"], state["objective"]
    report["envelope"] = {"file": e["file"], "bytes": e["bytes"], "sha256": e["sha256"]}
    check("prompt-digest", cdigest(objective) == binding.get("selectedPromptDigest"),
          computed=cdigest(objective), bound=binding.get("selectedPromptDigest"))
    check("prompt-verbatim-in-received", objective in text)
    check("revision", binding.get("proposalRevision") == proposal.get("revision"),
          bound=binding.get("proposalRevision"), current=proposal.get("revision"))
    check("target-identity", binding.get("targetIdentityDigest") == cdigest(proposal.get("targetIdentity")),
          bound=binding.get("targetIdentityDigest"))
    art = proposal.get("artifact") or {}
    if binding.get("sdrDigest"):
        got, want = segment(text), segment(objective)
        check("sdr-segment-present", got is not None)
        check("sdr-segment-bytes-equal", got is not None and got == want,
              receivedSha256=hashlib.sha256((got or "").encode()).hexdigest(),
              approvedSha256=hashlib.sha256((want or "").encode()).hexdigest())
        line = next((l for l in (got or "").splitlines() if l.startswith("SDR digest: ")), "")
        recomputed = cdigest(json.loads(json.dumps(art.get("document"), sort_keys=True)))
        check("sdr-digest", line == "SDR digest: " + binding["sdrDigest"] and binding["sdrDigest"] == recomputed,
              received=line[len("SDR digest: "):], bound=binding["sdrDigest"], recomputed=recomputed)
        doc = art.get("document") or {}
        ids = [r["id"] for r in doc.get("requirements", [])] + [a["id"] for a in doc.get("acceptanceCriteria", [])]
        missing = [i for i in ids if ("- " + i + " ") not in (got or "")]
        check("sdr-ids-case-exact", ids and not missing, ids=ids, missing=missing)
        report["sdr"] = {"sha256": hashlib.sha256((got or "").encode()).hexdigest(), "digest": binding["sdrDigest"]}
    else:
        check("intent-only-no-sdr", segment(text) is None and not art.get("documentDigest"))
    return report


def main(argv=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    expect = None
    if "--expect-executions" in argv:
        k = argv.index("--expect-executions")
        expect = int(argv[k + 1])
        del argv[k:k + 2]
    rec, state_path = Path(argv[0]), argv[1] if len(argv) > 1 else ""
    state = json.loads(Path(state_path).read_text()) if state_path else {}
    report = verify(rec, state, expect)
    print(json.dumps(report, indent=2, sort_keys=True))
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
