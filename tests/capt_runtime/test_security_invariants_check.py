"""Release Security "Security invariants" step: positive and negative controls.

The step used to be ``! grep -R ... capt_solo capt_runtime`` under ``bash -e``,
which never fails. These tests pin the defect, the replacement, and both
directions of the replacement on planted trees.
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPT = REPO / "scripts" / "check_security_invariants.py"
OLD_LINE = (
    "! grep -R -n -E 'aws_access_key|github_token|slack_token|stripe_key|rtk_cache_lookup|"
    "classify_auth\\(api_key' capt_solo capt_runtime"
)


def _run(cwd: Path, *roots: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *roots], cwd=cwd, capture_output=True, text=True, check=False
    )


def _tree(tmp_path: Path, files: dict[str, str]) -> Path:
    for rel, body in files.items():
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
    (tmp_path / "capt_solo").mkdir(exist_ok=True)
    (tmp_path / "capt_runtime").mkdir(exist_ok=True)
    return tmp_path


def test_repository_sources_pass():
    result = _run(REPO, "capt_solo", "capt_runtime")
    assert result.returncode == 0, result.stderr
    assert "security invariants: OK" in result.stdout


def test_workflow_uses_the_check_and_no_negated_grep():
    text = (REPO / ".github/workflows/release-security.yml").read_text()
    assert "python scripts/check_security_invariants.py capt_solo capt_runtime" in text
    assert "! grep" not in text


@pytest.mark.skipif(shutil.which("bash") is None or shutil.which("grep") is None, reason="needs bash+grep")
def test_original_negated_grep_was_a_no_op(tmp_path):
    """Defect evidence: the old line exits 0 under bash -e even when it matches."""
    tree = _tree(tmp_path, {"capt_runtime/leak.py": "aws_access_key = 'x'\n"})
    result = subprocess.run(
        ["bash", "-e", "-c", OLD_LINE + "\necho STEP_CONTINUED"],
        cwd=tree, capture_output=True, text=True, check=False,
    )
    assert "capt_runtime/leak.py" in result.stdout  # it matched
    assert result.returncode == 0 and "STEP_CONTINUED" in result.stdout  # and did not fail


@pytest.mark.parametrize(
    "rel, body",
    [
        ("capt_runtime/leak.py", "aws_access_key = os.environ['X']\n"),
        ("capt_solo/x.py", "token = cfg.github_token\n"),
        ("capt_runtime/notes.md", "set slack_token here\n"),
        ("capt_solo/pay.py", "def f(stripe_key):\n    pass\n"),
        ("capt_runtime/cache.py", "rtk_cache_lookup(key)\n"),
        ("capt_solo/auth.py", "classify_auth(api_key)\n"),
        # the label exemption is per file: the same label line elsewhere fails
        ("capt_runtime/other_patterns.py", '    "aws_access_key",\n'),
        # allowlisted file, but not a label line
        ("capt_runtime/secret_patterns.py", "aws_access_key = 1\n"),
        # allowlisted file, label line carrying a second forbidden token
        ("capt_runtime/secret_patterns.py", '    "stripe_key", rtk_cache_lookup,\n'),
        # allowlisted file, a label that is not in that file's allowlist
        ("capt_runtime/secret_patterns.py", '    "github_token",\n'),
        # never allowed, even shaped as a label in an allowlisted file
        ("capt_solo/memory/secrets.py", '    ("rtk_cache_lookup", None),\n'),
    ],
)
def test_planted_forbidden_token_fails(tmp_path, rel, body):
    tree = _tree(tmp_path, {rel: body})
    result = _run(tree, "capt_solo", "capt_runtime")
    assert result.returncode == 1, (result.stdout, result.stderr)
    assert rel in result.stderr


def test_detector_label_tables_pass(tmp_path):
    tree = _tree(
        tmp_path,
        {
            "capt_runtime/secret_patterns.py": '    (\n        "aws_access_key",\n        "aws-access-token",\n    ),\n        "stripe_key",\n        "slack_token",\n',
            "capt_solo/memory/secrets.py": '    ("aws_access_key", re.compile("A")),\n    ("github_token", re.compile("g")),\n',
        },
    )
    result = _run(tree, "capt_solo", "capt_runtime")
    assert result.returncode == 0, result.stderr


def test_pycache_is_skipped_but_other_binaries_are_scanned(tmp_path):
    tree = _tree(
        tmp_path,
        {"capt_runtime/__pycache__/m.cpython-313.pyc": "aws_access_key"},
    )
    assert _run(tree, "capt_solo", "capt_runtime").returncode == 0
    (tree / "capt_runtime" / "blob.bin").write_bytes(b"\x00\xffaws_access_key\x00")
    result = _run(tree, "capt_solo", "capt_runtime")
    assert result.returncode == 1 and "capt_runtime/blob.bin" in result.stderr


def test_missing_root_fails_closed(tmp_path):
    (tmp_path / "capt_solo").mkdir()
    result = _run(tmp_path, "capt_solo", "capt_runtime")
    assert result.returncode == 2 and "missing root: capt_runtime" in result.stderr


def test_no_roots_is_a_usage_error(tmp_path):
    assert _run(tmp_path).returncode == 2
