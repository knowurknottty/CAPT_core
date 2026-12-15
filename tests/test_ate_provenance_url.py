"""Pinned anti-token-extraction provenance must accept the pinned repository
over SSH (CI deploy key) and nothing else. Runs without the upstream package."""
from __future__ import annotations

import pytest

from capt_solo.components import anti_token_extraction as ate


def _prov(url):
    return {"version": ate.PINNED_VERSION, "commit": ate.PINNED_COMMIT, "url": url, "vcs": "git"}


@pytest.mark.parametrize("url", [
    "https://github.com/knowurknottty/anti-token-extraction",
    "https://github.com/knowurknottty/anti-token-extraction.git",
    # exactly what pip wrote in direct_url.json on hosted run 49659384112 attempt 3
    "ssh://git@github.com/knowurknottty/anti-token-extraction.git",
    "ssh://git@github.com/knowurknottty/anti-token-extraction",
])
def test_pinned_repository_over_https_or_ssh_is_verified(url):
    assert ate._provenance_verified(_prov(url)) is True


@pytest.mark.parametrize("url", [
    "ssh://git@github.com.evil.example/knowurknottty/anti-token-extraction.git",
    "ssh://git@github.com:2222/knowurknottty/anti-token-extraction.git",
    "ssh://attacker@github.com/knowurknottty/anti-token-extraction.git",
    "ssh://github.com/knowurknottty/anti-token-extraction.git",
    "ssh://git@github.com/someone-else/anti-token-extraction.git",
    "ssh://git@github.com/knowurknottty/anti-token-extraction-fork.git",
    "ssh://git@gitlab.com/knowurknottty/anti-token-extraction.git",
    "git+ssh://git@github.com/knowurknottty/anti-token-extraction.git",
    "git@github.com:knowurknottty/anti-token-extraction.git",
    "http://github.com/knowurknottty/anti-token-extraction",
    "file:///tmp/anti-token-extraction",
    "ssh://git:secret@github.com/knowurknottty/anti-token-extraction.git",
    "ssh://git@github.com//knowurknottty/anti-token-extraction.git",
    "ssh://git@github.com/knowurknottty/anti-token-extraction/extra.git",
    "ssh://git@github.com/knowurknottty/anti-token-extraction/../other.git",
    "ssh://git@github.com/knowurknottty/anti-token-extraction.git?x=1",
    "ssh://git@github.com/knowurknottty/anti-token-extraction.git#frag",
    " ssh://git@github.com/knowurknottty/anti-token-extraction.git",
    "ssh://git@[::1]/knowurknottty/anti-token-extraction.git",
    "ssh://git@140.82.112.3/knowurknottty/anti-token-extraction.git",
    "",
])
def test_any_other_origin_is_not_verified(url):
    assert ate._provenance_verified(_prov(url)) is False


def test_ssh_origin_still_needs_exact_commit_version_and_vcs():
    url = "ssh://git@github.com/knowurknottty/anti-token-extraction.git"
    assert ate._provenance_verified(dict(_prov(url), commit="0" * 40)) is False
    assert ate._provenance_verified(dict(_prov(url), version="0.0.1")) is False
    assert ate._provenance_verified(dict(_prov(url), vcs="hg")) is False


def test_workflow_provenance_step_uses_the_runtime_check():
    from pathlib import Path
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parents[1] / ".github/workflows/release-security.yml").read_text())
    step = next(s for s in wf["jobs"]["python"]["steps"] if s.get("id") == "anti_token_provenance")
    assert "_provenance_verified(p)" in step["run"]
    assert 'discover()["state"] == "present-ok"' in step["run"]
