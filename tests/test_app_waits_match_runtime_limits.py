"""The CAPT app must wait at least as long as the runtime may work.

The app's response waits live in Swift; the runtime limits live in Python.
This test reads both so a change on either side cannot leave the app giving
up on a run or a compile the runtime is still allowed to finish.
"""
from __future__ import annotations

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SWIFT = ROOT / "capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTRuntimeClient.swift"
COMPILER = ROOT / "desktop/prompt_compiler_provider.py"


def _swift_seconds(name: str) -> float:
    match = re.search(rf"static let {name}: TimeInterval = ([0-9_.]+)", SWIFT.read_text())
    assert match, name
    return float(match.group(1).replace("_", ""))


def test_app_run_wait_covers_the_longest_run_the_runtime_can_grant():
    from capt_runtime.drivers.provider import MAX_REQUEST_TIMEOUT_SECONDS

    assert _swift_seconds("approvedRunResponseDeadlineSeconds") >= MAX_REQUEST_TIMEOUT_SECONDS


def test_app_compile_wait_covers_the_local_compiler_limit():
    match = re.search(r"default_timeout = ([0-9_]+) if selection.endpoint_class == .local.", COMPILER.read_text())
    assert match, "local compiler default timeout not found"
    assert _swift_seconds("piCommandResponseDeadlineSeconds") >= float(match.group(1).replace("_", ""))
