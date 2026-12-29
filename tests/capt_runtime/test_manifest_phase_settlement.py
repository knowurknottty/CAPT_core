"""Synthetic shape and receipt witnesses. No tokenizer or public checker run."""
from dataclasses import replace
import json

import pytest

from capt_runtime.manifest_execution_contract import ManifestDenied
from capt_runtime.manifest_phase_settlement import canonical_artifact, artifact_receipt, check_receipt
from test_manifest_execution_contract import load
from test_manifest_phase_sources import fixture

SAMPLE = {"answers": {f"S{i}": i if i != 3 else None for i in range(1, 9)}, "notes": "café"}
VISIBLE = json.dumps(SAMPLE, ensure_ascii=False, indent=2)
ARTIFACT = canonical_artifact(VISIBLE)
REPORT = "Public check: S1 pass; S3 blank; S6 fail; S8 pass. Other slots are not checked."


@pytest.mark.parametrize("visible", [VISIBLE, "```json\n" + VISIBLE + "\n```"])
def test_exact_artifact_and_report_binding(visible):
    obj, _, _, _, _, task, slots = fixture()
    m = load(obj)
    a = artifact_receipt(m, attempt_id="c1", visible=visible, artifact=ARTIFACT, counted_tokens=2)
    r = check_receipt(m, receipt=a, visible=visible, artifact=ARTIFACT,
                      task_text=task, covered=slots, report=REPORT)
    assert r.invocation_id == r.attempt_id == "c1" and r.task_id == "t1"
    assert r.artifact_receipt_digest.startswith("sha256:")
    for wrong in (
        REPORT.replace("S3 blank", "S3 fail"),
        REPORT.replace("S6 fail", "S5 fail"),
        REPORT + " injected",
    ):
        with pytest.raises(ManifestDenied):
            check_receipt(m, receipt=a, visible=visible, artifact=ARTIFACT,
                          task_text=task, covered=slots, report=wrong)
    with pytest.raises(ManifestDenied, match="ARTIFACT_RECEIPT"):
        check_receipt(m, receipt=replace(a, invocation_id="c3"), visible=visible,
                      artifact=ARTIFACT, task_text=task, covered=slots, report=REPORT)
    with pytest.raises(ManifestDenied, match="TASK_HASH"):
        check_receipt(m, receipt=a, visible=visible, artifact=ARTIFACT,
                      task_text=task+" changed", covered=slots, report=REPORT)
    with pytest.raises(ManifestDenied, match="CANDIDATE_MISMATCH"):
        artifact_receipt(m, attempt_id="c1", visible=visible, artifact=ARTIFACT+" ", counted_tokens=2)
    with pytest.raises(ManifestDenied):
        artifact_receipt(m, attempt_id="c1", visible=visible, artifact=ARTIFACT, counted_tokens=3)


@pytest.mark.parametrize("bad", [
    "intro " + VISIBLE, VISIBLE[:-1], VISIBLE.replace('"S1": 1', '"S1": true'),
    VISIBLE.replace('"S1": 1', '"S1": 1.0'), VISIBLE.replace('"S1": 1', '"S1": 1234567890123456789'),
    VISIBLE.replace('"S1": 1', '"S1": 1, "S1": 2'), VISIBLE.replace('"S1": 1', '"S9": 1'),
    VISIBLE.replace("café", "\\ud800"), VISIBLE.replace('"S1": 1', '"S1": NaN'),
])
def test_malformed_visible_rejected(bad):
    with pytest.raises(ManifestDenied):
        canonical_artifact(bad)


def test_finalizer_has_no_checker_report():
    obj, _, _, _, _, task, slots = fixture()
    obj["calls"][1].update(call_role="finalizer", role_id="finalizer",
                            chain_index=0, step=1, artifact_order=["C1"])
    m = load(obj)
    a = artifact_receipt(m, attempt_id="c2", visible=VISIBLE, artifact=ARTIFACT, counted_tokens=2)
    with pytest.raises(ManifestDenied, match="CHECK_FINALIZER"):
        check_receipt(m, receipt=a, visible=VISIBLE, artifact=ARTIFACT,
                      task_text=task, covered=slots, report=REPORT)


def test_receipts_bind_distinct_reissues_even_for_identical_artifact():
    obj, _, _, _, _, task, slots = fixture()
    m = load(obj)
    a = artifact_receipt(m, attempt_id="c1", visible=VISIBLE, artifact=ARTIFACT, counted_tokens=2)
    b = artifact_receipt(m, attempt_id="c1-R1", visible=VISIBLE, artifact=ARTIFACT, counted_tokens=2)
    assert a.invocation_id == b.invocation_id and a.artifact_digest == b.artifact_digest
    first = check_receipt(m, receipt=a, visible=VISIBLE, artifact=ARTIFACT,
                          task_text=task, covered=slots, report=REPORT)
    second = check_receipt(m, receipt=b, visible=VISIBLE, artifact=ARTIFACT,
                           task_text=task, covered=slots, report=REPORT)
    assert first.attempt_id != second.attempt_id
    assert first.artifact_receipt_digest != second.artifact_receipt_digest
