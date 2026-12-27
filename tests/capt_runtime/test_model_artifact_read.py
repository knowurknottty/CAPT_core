import hashlib
from pathlib import Path

import pytest

from capt_runtime.model_artifact_read import (
    ModelArtifactReadError, artifact_path_for, read_model_artifact,
)

RUN = "dr-model-" + "a" * 24
DONE = {"state": "completed", "dispatchBoundary": "result_persisted"}


def staged(tmp_path, text="PROTOCOL {}\nanswer\n"):
    root = tmp_path / RUN
    root.mkdir()
    artifact_path_for(root, RUN).write_text(text, encoding="utf-8")
    return root, "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def call(root, digest, state=DONE, run=RUN, **kw):
    return read_model_artifact(driver_run_id=run, driver_run_state=state,
                               staging_dir=root, expected_artifact_digest=digest, **kw)


def code(fn):
    with pytest.raises(ModelArtifactReadError) as err:
        fn()
    return err.value.code


def test_returns_text_when_digest_matches(tmp_path):
    root, digest = staged(tmp_path)
    out = call(root, digest)["result"]
    assert out["digestVerified"] and out["text"].startswith("PROTOCOL") and not out["truncated"]


def test_refuses_tampered_file(tmp_path):
    root, digest = staged(tmp_path)
    artifact_path_for(root, RUN).write_text("PROTOCOL {\"x\":1}\n")
    with pytest.raises(ModelArtifactReadError) as err:
        call(root, digest)
    assert err.value.code == "ARTIFACT_DIGEST_MISMATCH"
    assert "text" not in err.value.as_response()


@pytest.mark.parametrize("state", [None, {"state": "running"}, {"state": "completed", "dispatchBoundary": "response_started"}])
def test_refuses_runs_not_persisted(tmp_path, state):
    root, digest = staged(tmp_path)
    assert code(lambda: call(root, digest, state=state)) in ("DRIVER_RUN_UNKNOWN", "DRIVER_RUN_NOT_COMPLETED")


@pytest.mark.parametrize("run", ["dr-model-../../etc", "dr-model-" + "A" * 24, "x"])
def test_refuses_bad_run_ids(tmp_path, run):
    root, digest = staged(tmp_path)
    assert code(lambda: call(root, digest, run=run)) == "DRIVER_RUN_ID_INVALID"


def test_refuses_bad_digest_format(tmp_path):
    root, _ = staged(tmp_path)
    assert code(lambda: call(root, "md5:abc")) == "EXPECTED_ARTIFACT_DIGEST_INVALID"


def test_refuses_symlink_out_of_staging(tmp_path):
    root = tmp_path / RUN
    root.mkdir()
    outside = tmp_path / "secret.md"
    outside.write_text("secret")
    artifact_path_for(root, RUN).symlink_to(outside)
    digest = "sha256:" + hashlib.sha256(b"secret").hexdigest()
    assert code(lambda: call(root, digest)) == "ARTIFACT_PATH_SYMLINK_REFUSED"


def test_missing_artifact(tmp_path):
    root = tmp_path / RUN
    root.mkdir()
    assert code(lambda: call(root, "sha256:" + "0" * 64)) == "ARTIFACT_MISSING"


def test_truncates_but_verifies_whole_file(tmp_path):
    root, digest = staged(tmp_path, "x" * 5000)
    out = call(root, digest, max_bytes=100)["result"]
    assert out["truncated"] and len(out["text"]) == 100 and out["sizeBytes"] == 5000
