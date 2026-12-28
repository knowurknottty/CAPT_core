# Manifest execution authority R1 — policy-layer candidate

Status: **development only / not dispatchable**. This change adds reusable pure
contract and admission predicates. It does not introduce a RuntimeService
command, new grant, transport, credential lookup, live ledger mutation, or
provider execution. A passing unit test is not execution authority.

## Security boundary

The orchestrator must ultimately supply only a grant identifier and an attempt
identifier. RuntimeService must derive trusted state and code/build identity,
consume an exact human approval once, and create the immutable grant and
invocation projection atomically. Neither a valid manifest object nor a returned
Admission is an execution permit.

The normalized manifest schema is provisional until source normalization and
domain-specific graph rules are pinned. Raw schedule and call-list commitments
are checked, but this layer does not prove that the normalized graph is an
exact derivation of those inputs. RuntimeService must make that comparison
before an approval request can be issued. Likewise, the committed route,
compiler, build, credential, validator and tokenizer hashes must be resolved
and verified against actual artifacts; fields are commitments, not attestations.

## Persistence integration requirements

1. Reuse authenticated human decisions and the existing commitment/approval
   machinery; do not add a second grant issuer.
2. Add an immutable grant stream and separate indexed per-attempt streams or
   equivalent EventStore-backed event projections. Logical and physical attempt
   identities are distinct. Reserve call/token/nano-USD liability before
   dispatch and commit atomically with the unique identity. The admission
   projection must be rebuilt deterministically from authoritative events.
3. Use a real clock under the admission transaction. Authenticate and fence
   revocation and expiry again at the irreversible send boundary. A replayed
   reservation receipt is never a fresh permit. The adapter must reject
   stale dispatch authority and preserve crash evidence.
4. Bind artifact ancestry, explicit role, chain index, artifact reading order,
   task/row/wave position, route settings, exact prompt derivation, and allowed
   completion omission predicates to the source normalization. In particular,
   an earlier row-local step is not necessarily an eligible chain ancestor.
   Cross-model isolation is by distinct immutable grant and artifact namespace.
5. Reserve maxima with integer units, including every open/unknown attempt.
   Settlement is per-attempt, once only. Unknowns retain their full component
   hold, actual overruns remain visible, and provider mismatch/overrun triggers
   an admission fence. Account-level limits span concurrent grants.
6. A proven-zero refusal or proven non-dispatch needs verified evidence from
   trusted boundary records, not an orchestrator assertion or a bare digest.
   Uncertain external outcome remains indeterminate and permanently
   non-retryable by the scheduler. Stop the affected row, not unrelated tasks.
   Explicit protocol omissions require a frozen predicate and proof event.
7. Provider transport must be a single attempt with no redirects, automatic
   retries, implicit tools, continuation context, or prompt wrappers. Retain
   raw request/response digests separately from extracted artifacts; never
   persist raw credentials. Requested route and served evidence are separate.
8. Extend replay, checkpoint, unresolved-reservation, recovery, migration,
   rollback and runtime identity verification together. No release may hide
   unresolved liability or treat old reservations as renewed authority.

## Current executable scope

Run from the checkout root:

```sh
PYTHONPATH=. python -m unittest discover -s tests/capt_runtime -p 'test_manifest_execution_contract.py' -v
```

The 32 synthetic tests cover exact byte/file/commit commitments, schema and
graph invariants, immutable identifiers, integer liability, unknown cost and
overruns, policy-level replay/reissue/order/expiry/revocation predicates,
indeterminate-row fencing, and positive interleaving of twelve tasks with
denial of a thirteenth until a task completes.

They do not establish authenticated issuance, durable transactional admission,
concurrent race safety, actual transport behavior, prompt equivalence,
provider evidence, restart recovery, release compatibility, or production
throughput. The complete integration suite must exercise those mechanisms,
including real isolated EventStore/RuntimeService with a fake transport and
OS-enforced network denial. No provider calls are needed for that qualification.

## Important limitations

- The policy currently scans the trusted projection; full-scale throughput,
  contention and ledger scaling are unmeasured. Indexing at the persistence
  boundary must not change policy semantics.
- The policy expects the caller to validate actual approval, derive history,
  verify evidence, settle once and authenticate revocation. Admitting directly
  from caller-provided projections would violate the authority architecture.
- This first cut must not be installed or registered as an executable runtime
  operation. All production authority gates remain open.

## R2 policy revision

The normalized manifest is version 2 (a deliberately incompatible provisional
schema). It carries call sequence, chain and step, role, artifact order and
visible-artifact limit; token ceilings equal their exact summed limits, and
money uses units of $0.0000000001. Same-wave starts are ordered without waiting
for settlement. Exhausted reissues immediately fence their row. The policy
checks the sole finalizer-omission predicate and reconstructs a conservative
lower bound on total liability inclusive of settled usage. Trusted receipt
evidence and once-only settlement are still required at RuntimeService.

A separate effect-free route-probe compiler verifies exact source commitments
and compiles the fixed 3-probe / 96-burst qualification shape from the pinned
CSV, prompt JSONL and request settings. It has no task or row fiction, no
reissues, exact prompt/request digests, and a failed-probe gate. It is not a
transport implementation or an authenticated grant. A 7,208-second deadline is
represented, not actually awaited or enforced by the runtime.

46 synthetic unit tests pass across both policy modules. The prior 32-test
count above describes the initial revision only. The remaining requirements
include authentication, durable event replay and reservations, source parity
for study manifests, continuation grants with phase-global attempt history,
phase pause and first-event outcome classification, actual send fencing,
provider receipt verification, and all runtime qualification gates.

## R3 policy-only checkpoint

The R0 policy now requires a typed per-attempt projection, phase and account
liability, account budget ceilings and prior-grant attempt IDs. It computes
both projected reservations using integer units, includes unknown components at
full hold, rejects unknown usage on a passing probe, rejects earlier-grant
attempt-ID reuse, and fences prior measured overruns. The account budget is
explicitly assumed to include the phase and all other grants in the account's
budget epoch. Projection completeness, attribution and atomic reservation are
still RuntimeService responsibilities; a caller cannot self-attest these inputs.
The study manifest's dollar ceiling must now equal the exact sum of call maxima.

There is no new command, authenticated grant issuer, actual transport, durable
reservation, or runtime wiring in this checkpoint. The next seam is the existing
`RuntimeService.issue_grant_from_human_approval` and `reserve_use` pattern, with
an EventStore aggregate-version fence spanning the grant, attempt identity and
account liability. Existing `reserve_use` alone does not establish account-wide
atomicity or protect the network send boundary. Dispatch replay must not reuse
an earlier reservation receipt. A persisted pre-send marker needs independent
recovery classification: after a crash at the send boundary, uncertainty must
retain the hold, never authorize another send.
