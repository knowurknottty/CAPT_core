# Manhattan offline fixture reproduction (not host qualification)

Use a clean scratch checkout of the exact nominated commit and tree. No live
CAPT, real grant or credentials, study task/answer bank, or model inference.
Do not change host permissions or resource limits without a separate decision.

## Prerequisites

Install dependencies only in the designated scratch environment with the
required approval. Record exact Python, pytest, cryptography, Node, npm and
TypeScript versions. The TypeScript package specifies 5.9.3. From a clean
checkout, prepare it with:

    npm --prefix contracts/generated/typescript install --no-audit --no-fund --package-lock=false
    npm --prefix contracts/generated/typescript run build

This deliberately avoids generating an untracked lockfile. The narrowly scoped
node_modules and dist paths are ignored; a newly generated package-lock.json
is **not** ignored. Do not hide unrelated dirty files in .git/info/exclude.
If using an existing compiler, record its actual version and do not claim a
match with 5.9.3 unless verified. Package versions do not establish a
hash-locked dependency closure.

Record the file-descriptor soft and hard limits (e.g. Python
resource.getrlimit(resource.RLIMIT_NOFILE)) before the suite. A reported
256-descriptor soft limit failed 11 burst/storage tests in Muse's R44 review;
that environmental failure is part of the evidence, not an acceptance result
or proof of the minimum viable limit. Any separately approved prepared host
run must report the changed limit, retain the first run, and use the same
guard and pinned wrapper. Don't silently raise limits.

## Checks

From repository root (redirect stdout and stderr to new logs outside the
checkout):

    python scripts/manhattan_pinned_check.py -- ruff check --isolated --no-cache --select F821,F822,F823 capt_runtime tests scripts/manhattan_pinned_check.py scripts/manhattan_loopback_guard.py
    python scripts/manhattan_pinned_check.py -- python contracts/tools/check_drift.py
    python scripts/manhattan_pinned_check.py -- python -c 'import sys,runpy; runpy.run_path("scripts/manhattan_loopback_guard.py"); import pytest; sys.exit(pytest.main(["-q","-rs",*sys.argv[1:]]))' tests/capt_runtime/test_manifest*.py tests/capt_runtime/test_contracts.py tests/capt_runtime/test_provider_http_evidence.py tests/capt_runtime/test_offline_probe_http.py tests/capt_runtime/test_human_approval_capability_binding.py

Use the same interpreter for wrapper and tests; record all attempts including
prep failures. The fixture guard is the original byte-identical file
(SHA-256 6199f6216584ee5902e2c25e268b91d276e115f2d84e5dda3e69c4c9d66446cb).
It denies system DNS and non-loopback IP TCP connect/bind in Python only;
it is not subprocess, C-level socket, or OS isolation. AF_UNIX is allowed.

The wrapper logs clean before/after Git identity, exact argv, interpreter,
platform and outcome. It cannot detect writes to ignored files, or
modifications restored between snapshots. This is not cryptographic
attestation or dependency, serving identity or host qualification proof.

The workflow checks the same static scope. Branch push alone does not trigger
the M0-A workflow; a PR into main or push to its configured branches is
required. Do not open a PR or merge merely to exercise this without the
operator's disposition.

Keep the host qualification separate: T1–T10, crash/burst, T21 credential
mutation, cross-process owner and shared-account proof require their own
exact plan, authority and independent evidence. No scientific run or results
are implied by fixture passes.
