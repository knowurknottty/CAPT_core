"""Independent P1a replay predicates for artifact/checker receipts.

A receipt is evidence only after the trusted host ran the committed
validator, tokenizer and (for work) authenticated checker. These pure
functions do not confer authority, accept a provider-zero claim, run a
checker, or mark an attempt terminal. The host must derive all inputs from
the signed manifest, durable wire and its own authenticated observations.
"""
from dataclasses import dataclass, asdict
import json
import re

from .manifest_execution_contract import Manifest, ManifestDenied, _require, _integer, digest
from .manifest_phase_sources import SLOTS, canonical, verify_task

MAX_REPLY_CHARS = 20_000
ARTIFACT_TOKEN_CEILING = 1500
_REPORT = re.compile(r"Public check: (S[1-8] (?:pass|fail|blank)(?:; S[1-8] (?:pass|fail|blank)){3})\. Other slots are not checked\.")


def _unique(pairs):
    result = dict(pairs)
    _require(len(pairs) == len(result), "MEA_ARTIFACT_DUPLICATE_KEY")
    return result


def _reject(_):
    raise ManifestDenied("MEA_ARTIFACT_NONINTEGER")


def _number(text):
    _require(len(text.lstrip("-")) <= 18, "MEA_ARTIFACT_INTEGER_LENGTH")
    return int(text)


def canonical_artifact(visible: str) -> str:
    """Reproduce only the source validator's deterministic shape/format.

    Not a substitute for the pinned model-specific tokenizer or validator.
    No token-count or success is inferred from an acceptable shape.
    """
    _require(type(visible) is str and len(visible) <= MAX_REPLY_CHARS,
             "MEA_ARTIFACT_VISIBLE")
    body = visible.strip()
    if body.startswith("```") and body.endswith("```") and "\n" in body:
        first, rest = body[3:-3].split("\n", 1)
        _require(first.strip() in {"", "json"}, "MEA_ARTIFACT_FENCE")
        body = rest.strip()
    try:
        obj = json.loads(body, object_pairs_hook=_unique, parse_int=_number,
                         parse_float=_reject, parse_constant=_reject)
    except (ValueError, RecursionError) as exc:
        if isinstance(exc, ManifestDenied):
            raise
        raise ManifestDenied("MEA_ARTIFACT_JSON") from exc
    _require(type(obj) is dict and set(obj) == {"answers", "notes"}
             and type(obj["notes"]) is str and type(obj["answers"]) is dict
             and set(obj["answers"]) == set(SLOTS), "MEA_ARTIFACT_FIELDS")
    _require(all(v is None or type(v) is int for v in obj["answers"].values()),
             "MEA_ARTIFACT_ANSWER_TYPE")
    text = json.dumps({"answers": {slot: obj["answers"][slot] for slot in SLOTS},
                       "notes": obj["notes"]}, separators=(", ", ": "), ensure_ascii=False)
    try:
        text.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ManifestDenied("MEA_ARTIFACT_UTF8") from exc
    return text


@dataclass(frozen=True, slots=True)
class ArtifactReceipt:
    invocation_id: str
    attempt_id: str
    row_id: str
    manifest_digest: str
    visible_digest: str
    artifact_digest: str
    artifact_tokens: int
    validator_digest: str
    tokenizer_digest: str


def artifact_receipt(manifest: Manifest, *, attempt_id: str, visible: str,
                     artifact: str, counted_tokens: int) -> ArtifactReceipt:
    """Verify the committed validator's result against exact durable text.

    counted_tokens must be observed by the pinned validator. A checked numeric
    bound cannot replace execution of that validator and its tokenizer.
    """
    _require(type(manifest) is Manifest and manifest.phase in {"P1a", "P1b", "P2"}
             and attempt_id in manifest.attempts, "MEA_ARTIFACT_SCOPE")
    call = manifest.calls[manifest.attempts[attempt_id]]
    _require(type(artifact) is str and canonical_artifact(visible) == artifact,
             "MEA_ARTIFACT_CANDIDATE_MISMATCH")
    _integer(counted_tokens, 1, min(ARTIFACT_TOKEN_CEILING, call.max_visible_artifact))
    return ArtifactReceipt(call.invocation_id, attempt_id, call.row_id, manifest.manifest_hash,
                           digest(visible.encode()), digest(artifact.encode()), counted_tokens,
                           manifest.validator_hash, manifest.tokenizer_hash)


def checked_report(artifact: str, covered: tuple[str, ...], report: str) -> dict[str, str]:
    """Verify exact canonical report grammar and checked-slot/blank binding."""
    _require(type(covered) is tuple and len(covered) == 4
             and covered == tuple(slot for slot in SLOTS if slot in covered),
             "MEA_CHECK_SLOTS")
    _require(type(artifact) is str, "MEA_CHECK_ARTIFACT_CANONICAL")
    # The shown canonical artifact can be longer than its original compact
    # reply. Match the source input contract's compact-reparse rule.
    try:
        compact = json.dumps(json.loads(artifact, object_pairs_hook=_unique),
                             separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    except (ValueError, RecursionError) as exc:
        raise ManifestDenied("MEA_CHECK_ARTIFACT_CANONICAL") from exc
    _require(canonical_artifact(compact) == artifact, "MEA_CHECK_ARTIFACT_CANONICAL")
    _require(type(report) is str, "MEA_CHECK_REPORT")
    matched = _REPORT.fullmatch(report)
    _require(matched is not None, "MEA_CHECK_REPORT")
    pairs = [pair.split(" ") for pair in matched.group(1).split("; ")]
    _require(tuple(slot for slot, _ in pairs) == covered, "MEA_CHECK_REPORT_SLOTS")
    answers = json.loads(artifact)["answers"]
    _require(all((verdict == "blank") == (answers[slot] is None) for slot, verdict in pairs),
             "MEA_CHECK_BLANK_CONFLICT")
    return dict(pairs)


@dataclass(frozen=True, slots=True)
class CheckReceipt:
    artifact_receipt_digest: str
    invocation_id: str
    attempt_id: str
    task_id: str
    task_hash: str
    report_digest: str


def check_receipt(manifest: Manifest, *, receipt: ArtifactReceipt, visible: str,
                  artifact: str, task_text: str, covered: tuple[str, ...],
                  report: str) -> CheckReceipt:
    """Bind checker observation to a specific validated artifact and task.

    report must come from the committed public-check client connected to its
    authenticated service identity; these predicates cannot attest that I/O.
    """
    _require(type(receipt) is ArtifactReceipt, "MEA_CHECK_RECEIPT")
    expected = artifact_receipt(manifest, attempt_id=receipt.attempt_id, visible=visible,
                                artifact=artifact, counted_tokens=receipt.artifact_tokens)
    _require(receipt == expected, "MEA_CHECK_ARTIFACT_RECEIPT")
    call = manifest.calls[receipt.invocation_id]
    _require(call.call_role == "work", "MEA_CHECK_FINALIZER")
    row = manifest.rows[call.row_id]
    verify_task(manifest, row.row_id, text=task_text, covered=covered)
    checked_report(artifact, covered, report)
    return CheckReceipt(digest(canonical(asdict(receipt))), receipt.invocation_id, receipt.attempt_id,
                        row.task_id, row.task_hash, digest(report.encode()))
