"""Read a model run's staged answer through CAPT, with its digest re-checked.

The arena (or any client) holds the run receipt CAPT returned from capt_model_run,
including artifactDigest. This read refuses to return text unless the staged file
still hashes to that digest, so what reaches the caller is provably what CAPT staged.
It is a read-only query: it records no event and never touches anything outside the
run's own staging directory.
"""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Any, Dict, Optional

MAX_ARTIFACT_READ_BYTES = 4 * 1024 * 1024
_RUN_ID = re.compile(r"^dr-model-[0-9a-f]{24}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


class ModelArtifactReadError(ValueError):
    """Refusal with a stable code; details never include file contents."""

    def __init__(self, code: str, **details: Any) -> None:
        super().__init__(code)
        self.code = code
        self.details = details

    def as_response(self) -> Dict[str, Any]:
        return {"ok": False, "error": self.code, **self.details}


def artifact_path_for(staging_dir: Path, driver_run_id: str) -> Path:
    return staging_dir / f"provider-analysis-{driver_run_id}.md"


def read_model_artifact(
    *,
    driver_run_id: str,
    driver_run_state: Optional[Dict[str, Any]],
    staging_dir: Path,
    expected_artifact_digest: str,
    max_bytes: int = MAX_ARTIFACT_READ_BYTES,
) -> Dict[str, Any]:
    run_id = str(driver_run_id or "")
    if not _RUN_ID.fullmatch(run_id):
        raise ModelArtifactReadError("DRIVER_RUN_ID_INVALID")
    expected = str(expected_artifact_digest or "")
    if not _DIGEST.fullmatch(expected):
        raise ModelArtifactReadError("EXPECTED_ARTIFACT_DIGEST_INVALID")
    if not 1 <= int(max_bytes) <= MAX_ARTIFACT_READ_BYTES:
        raise ModelArtifactReadError("MAX_BYTES_RANGE", maxAllowed=MAX_ARTIFACT_READ_BYTES)
    if not isinstance(driver_run_state, dict):
        raise ModelArtifactReadError("DRIVER_RUN_UNKNOWN", driverRunId=run_id)
    state = driver_run_state.get("state")
    boundary = driver_run_state.get("dispatchBoundary")
    if state != "completed" or boundary != "result_persisted":
        raise ModelArtifactReadError(
            "DRIVER_RUN_NOT_COMPLETED", driverRunId=run_id,
            state=state, dispatchBoundary=boundary,
        )

    root = Path(staging_dir)
    path = artifact_path_for(root, run_id)
    if path.is_symlink():
        raise ModelArtifactReadError("ARTIFACT_PATH_SYMLINK_REFUSED", driverRunId=run_id)
    try:
        resolved_root = root.resolve(strict=True)
        resolved = path.resolve(strict=True)
    except (FileNotFoundError, OSError):
        raise ModelArtifactReadError("ARTIFACT_MISSING", driverRunId=run_id) from None
    if resolved.parent != resolved_root or not resolved.is_file():
        raise ModelArtifactReadError("ARTIFACT_PATH_OUTSIDE_STAGING", driverRunId=run_id)

    data = resolved.read_bytes()
    actual = "sha256:" + hashlib.sha256(data).hexdigest()
    if actual != expected:
        raise ModelArtifactReadError(
            "ARTIFACT_DIGEST_MISMATCH", driverRunId=run_id,
            expectedArtifactDigest=expected, actualArtifactDigest=actual,
        )
    truncated = len(data) > int(max_bytes)
    return {
        "ok": True,
        "result": {
            "driverRunId": run_id,
            "artifactDigest": actual,
            "digestVerified": True,
            "sizeBytes": len(data),
            "truncated": truncated,
            "text": data[: int(max_bytes)].decode("utf-8", errors="replace"),
        },
    }
