"""--serve must leave the native app able to reach the scratch runtime.

Found during the hands-on macOS walkthrough (2026-12-12): the app resolves its
operator CLI from <CAPT_STATE_DIR>/runtime-venv/bin/capt-ui. The scratch daemon
did not provide one, so the app reported "CAPT operator CLI missing" and no
prompt could run. These tests drive the real launcher against a real daemon.
"""
from __future__ import annotations

import os
import stat
import subprocess

import pytest

from tests.capt_runtime.pass_daemon import PassDaemon
from tests.capt_runtime.swift_pass_probe import OPERATOR_SHIMS, write_operator_shims
from tests.test_pass_operator_controls import _Router

pytestmark = pytest.mark.usefixtures("ephemeral_state_key")


@pytest.fixture()
def daemon(tmp_path):
    d = PassDaemon(tmp_path.resolve(), _Router())
    d.start()
    state = d.token.parent
    (state / "runtime.sock").symlink_to(d.sock)
    (state / "runtime.token").symlink_to(d.token)
    yield d
    d.close()


def test_operator_launchers_reach_the_scratch_daemon(daemon):
    state = daemon.token.parent
    written = write_operator_shims(state, daemon.env)
    assert [p.name for p in written] == [name for name, _ in OPERATOR_SHIMS]
    for path in written:
        assert path.parent == state / "runtime-venv" / "bin"
        mode = stat.S_IMODE(path.stat().st_mode)
        assert mode & stat.S_IXUSR and not mode & (stat.S_IRWXG | stat.S_IRWXO)
    env = {k: v for k, v in os.environ.items() if k not in ("CAPT_STATE_KEY_B64", "PYTHONUNBUFFERED")}
    env.update(CAPT_STATE_DIR=str(state), HOME="/nonexistent-operator-home")
    proc = subprocess.run([str(state / "runtime-venv/bin/capt-ui"), "status"], env=env,
                          capture_output=True, text=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    assert "healthy" in proc.stdout and "integrity:           ok" in proc.stdout


def test_launchers_pin_scratch_home_and_key_never_the_login_keychain(daemon):
    state = daemon.token.parent
    for path in write_operator_shims(state, daemon.env):
        text = path.read_text()
        assert "unset PYTHONUNBUFFERED" in text
        assert "HOME=%s" % daemon.env["HOME"] in text
        assert "CAPT_STATE_KEY_B64=%s" % daemon.env["CAPT_STATE_KEY_B64"] in text
        assert str(daemon.root) in daemon.env["HOME"]
