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
