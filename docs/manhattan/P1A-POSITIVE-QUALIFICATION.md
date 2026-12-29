# P1a synthetic positive-path qualification

**Status: host execution requires a separate exact-pin authorization.**
This document is a test procedure, not a grant or authorization to alter the
VM. The R58/R61 offline grants and R0 evidence do not authorize this candidate.
No protected task, answer key, study checker, model credential or live call is
needed. The synthetic checker has only one invented task. It does not attest
the study checker, the host provider, or a scientific result.

## Inputs and custody

- Clean checkout at the exact commit/tree named in the handoff, including
  these scripts. Root-owned, immutable deployment is independently qualified.
- The delivered **source-only** folder (not a protected package); its
  SHA256SUMS file must hash to
  `9b36fe03669017418a20529fd515a7010b3293bbdf88f78c4f4f0f87c19e87e5`.
  The plan reads only eleven explicitly named source files and their register.
- Separately delivered tokenizer bytes in `tokenizers/<model-key>/<name>`,
  matching the author PINS.json. The actual compiler/validator checks root
  custody of these inputs and all ancestor directories, not just filenames.
  Exact Python dependencies: tokenizers 0.23.3, tiktoken 0.14.0,
  regex 2026.12.31; record Python, cryptography and pytest versions.
- Qualified Linux host: distinct, existing non-root execution and checker
  accounts. Operator provides an immutable source tree, a new scratch path
  under an execution-owned parent, and a dedicated checker-owned directory
  with traversal/socket access for the execution UID through a shared group.
  Neither the checker directory nor its ancestors may be group/world-writable;
  ancestors must be root- or checker-owned. Checker database is private to the
  checker. Use fresh paths per model, with `initialReports: 0` in the checker
  ready receipt.
- Both processes must run in the same independently established network
  namespace with **only lo** (inspect with `ip -o link show`, not stale sysfs).
  No network installation during testing. No credentials in either environment.
  Do not make accounts, install packages, or alter the VM under this document.

## Reproduction

Set `SRC` to the approved absolute source-only directory. At the clean repo
root, run with the exact prepared interpreter. Preserve stdout, stderr and
exit status separately for every command; use the pinned-check wrapper for
clean-tree and identity evidence. For each of DSV41F, GLM53F and QW35B:

```sh
python3 scripts/manhattan_pinned_check.py -- python3 scripts/manhattan_p1a_positive_qualification.py \
  --source-root "$SRC" \
  --source-register-digest sha256:9b36fe03669017418a20529fd515a7010b3293bbdf88f78c4f4f0f87c19e87e5 \
  --model "$MODEL" --plan-only
```

Plan-only verifies the source register, source/route/derivation commitments,
deterministic synthetic CSV bindings, signed in-memory fixture grant,
initial reservation plan and replay. It does not read actual tokenizer files,
run the compiler/validator/checker or prove host custody.

Only after separate approval and preparation, the operator starts this
command **as checker UID** inside the isolated namespace. Set SOCKET and DB to
paths under the dedicated checker-owned directory, EXEC_UID to the actual
non-root execution-account UID. Record the ready receipt before proceeding.

```sh
python3 scripts/manhattan_pinned_check.py -- python3 scripts/manhattan_p1a_synthetic_checker.py \
  --socket "$SOCKET" --database "$DB" --client-uid "$EXEC_UID" --max-requests 10
```

Then, **as execution UID** in the same namespace with CHECK_UID set to the
actual checker-account UID and SCRATCH to a nonexistent absolute path:

```sh
python3 scripts/manhattan_pinned_check.py -- python3 scripts/manhattan_p1a_positive_qualification.py \
  --source-root "$SRC" \
  --source-register-digest sha256:9b36fe03669017418a20529fd515a7010b3293bbdf88f78c4f4f0f87c19e87e5 \
  --model "$MODEL" --checker-socket "$SOCKET" --checker-uid "$CHECK_UID" --scratch "$SCRATCH"
```

Expected: nine TLS POSTs and nine terminal generation-record GETs over
AF_UNIX socketpairs with the same locally generated TLS peer, exact independent
request-body and GET witnesses, seven validated work artifacts with
pass/blank/fail/pass checker reports, one malformed work artifact rejected,
c4 uses c2 rather than invalid c3, one valid finalizer without a check,
complete logical dispositions, conservative 118800-token liability and
90 cost units of **synthetic local-peer** cost. Replay and reopen must agree.
Checker accepts an exact report replay and refuses a changed artifact and
finalizer request. Ten checker connections; seven unique reports. Both logs
must show the same namespace identity and distinct non-root UIDs, and the
checker program digest must match the manifest commitment.

A missing ready receipt, mismatched identity, failure, skip, timeout or
unexpected exit is not a pass. Stop the test rather than substitute a source,
tokenizer, checker, UID or network policy. Preserve failure logs and scratch
evidence; leave cleanup and any VM changes to the separately approved procedure.
Single-grant boundary: pending reviewed continuation semantics, each ledger
admits at most one grant per phase and exact signed model identity, including
after pause, expiry, zero proof or closure. A second grant cannot reset
attempt IDs, first-reservation time, row outcomes or account exposure, even
with changed credential or route commitments. Different models and phases
still share the separately signed account ceilings. A changed-setting
same-model restart is also refused in this ledger, rather than silently
creating a new history. This is a conservative restriction of the staged
single-grant qualification; it does not implement C7 continuation. A paused
study must be reported as halted pending a separately reviewed continuation
and explicit authorization, not relaunched on a fresh ledger.

Neither the script nor the Python audit hook is sufficient by itself to
establish OS isolation. Independent host crash/burst, cross-process ownership,
negative custody and peer-substitution checks remain separately required.
