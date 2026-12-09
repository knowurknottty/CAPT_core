# Independent ledger anchor: bounded crash-state qualification

**Executable specification only.** Baseline
`5a65b559624a212f67ab2067b5732d5c9fce83b7`. This adds no RuntimeService,
EventStore, VFS, native anchor, restore or product wiring. The parent design is
[the descriptor-bound writable bridge](LEDGER_WRITABLE_BRIDGE_DESIGN.md).
The independent design review
[AN-01 through AN-05 and RS-01](https://chatgpt.com/c/6b1838f6-28c8-83ea-8330-dd5ae16e4062?messageId=0b3f6e57-71c4-4fdd-bfd6-f3628e552f84)
is the provenance of the specific adversarial conditions, not authority to
activate any of them.

## Contract modeled

One instance, one frozen command, two writer generations, one atomic anchor
record and one possible local effect. The model separates anchor state
(none/pending/certified/aborted), durable local truth (prior, exact candidate,
conflicting successor), and what the caller knows (intent or certificate
seen). Dropped responses clear knowledge, not effects. An explicit in-flight
prepare represents delayed delivery: a fresh lookup saying “not yet seen”
does not prove the outstanding request will never arrive. A real protocol
must retain the same exact intent/idempotency key and obtain a fresh answer
from a candidate-aware authority; if even a lookup cannot establish a
definite disposition, hold. Do not submit a second mutation or replace the
intent. A signed terminal absence/non-admission receipt is different from a
timeout or a momentary absence.

Freeze the previous head, instance, schema/policy, writer generation, command
identity/fingerprint, event assignment, time, stream version, next sequence
and logical payload before preparing. The modeled successor digest varies
each of those fields independently. Predict the logical successor, not its
random encryption nonce or byte-level SQLite representation. A different
valid successor with the same outward-looking reply is a conflict. This
fixture serialization/digest is not a new protocol encoding or
cryptographic conformance claim.

Normal visibility is **certification-bounded**. When local has advanced but
certification is pending or unsafely observed, normal readers get no current
head; no normal event/aggregate receipt, export or outbox action can use the
uncertified local result. When both local and anchor still have the prior
head, the prior state may be visible. Recovery uses separately authorized
diagnostics, not the public stream. Historical receipt verification is a
separate read: it proves a certified past outcome, not the current health,
head or write authority. A real implementation must mediate every read and
effect path; direct SQLite access would bypass the modeled decision.

## Crash and lost-response table

| Actual durable state and caller observation | Required decision | Evidence here |
|---|---|---|
| No prepared intent | Do not mutate the local store. | Modeled denial. |
| Prepare reply lost; original intent pending | Look up that exact intent; do not create a new intent or commit before recovering authorized status. | Modeled; includes lookup before delayed delivery. |
| Prepare arrives after generation is fenced | Reject old writer's pending creation. | Modeled, assuming physical fence and trusted authority. |
| Journal created, episode publication lost | Quarantine or deny journal mutation until independently authenticated provenance; absence of ACK is not absence of the record. | Requirement only. No journal is modeled. |
| Journal durable, main write interrupted | Main may resolve only to prior or expected using an independently authorized, authenticated recovery profile; unknown data/episode holds. | Requirement only. Logical prior/candidate inputs are modeled, not SQLite recovery. |
| Local commit exact; anchor pending | No ordinary new-head visibility, receipt, export or effect. Recover exact deterministic candidate and finalize once. | Modeled. |
| Local commit yields a different successor | Quarantine even if outward result matches. | Modeled; every frozen input sensitivity checked. |
| Anchor finalized; response lost | Recover original certificate by exact lookup. No local redispatch, recreate or abort. | Modeled. |
| Pending intent, prior restored | Abort only with positive proof of **no commit** after fencing; equal-looking prior bytes alone do not prove that. | Modeled with proof as an explicit trusted input. |
| Local behind certified head | No writable attach and no current success. Preserve historical evidence separately. | Modeled. |
| Registry/anchor conflict or same-history restore from stale/wrong enrollment | Refuse. Fresh, equal-head staged snapshot under original cryptographic identity and new physical enrollment is a separate authorization. | Modeled rejection and equal-head recovery; no byte restore. |
| Old writer returns after timeout/expiry | Expiry is not physical exclusion. Recovery requires positively fencing prior OS writer; old generation cannot extend or finish after replacement. | Modeled assumption, not an operational fencing proof. |
| Anchor down, stale or unavailable | Initial policy fails closed; no implicit provisional local work, rebasing or fallback. | Modeled; operational latency/outage cost not measured. |

A valid historical AEAD identity and a present storage enrollment are two
independent bindings. The model rejects a foreign identity even at the same
head, and a correct old identity tied to a stale enrollment. The “equal
restore” input represents private verification of staged bytes, policy,
fresh anchor and authorized enrollment already having succeeded. It does
not authorize rekeying, relabel ciphertext, assert artifact completeness or
implement rollout. Even a matching ledger snapshot may leave non-ledger
artifact retention or disclosure state unavailable.

## Reproduce and interpret

Run `python -B -m pytest -q -s tests/capt_runtime/test_ledger_anchor_model.py`
from the isolated checkout. The traversal exhausts the reachable graph for
its specified finite event alphabet; the directed cases pin the intended
acknowledgment, visibility and restore semantics. For the tested artifact:
**24 tests passed, 131 reachable model states and 3,275 modeled transitions**.
The model uses no runtime imports, databases, subprocesses, filesystem writes,
network or credential. It supplies checks, not an independent formal model
of all real systems: one command/instance, fixed payload and two generations;
no arbitrary concurrency, malicious anchor, implementation reuse, old
enrollment rekey, clock mechanics, SQLite state, OS VM/power-loss, lock/FD
behavior, journal provenance, data availability or effects outside the model.

**Implementation gates remain open.** Build a dedicated synthetic writer/anchor
test only under separate scope. Force delays and real process deaths on both
sides of anchor and local durability boundaries; prove clock expiry cannot
leave two physical writers, prove actual exclusion and descriptor lifetime,
qualify the exact SQLite/OS VFS ordering and reserved lock/sidecar semantics,
and audit all normal reads, receipts and egress for provisional visibility.
A journal inode and episode alone do not prove journal content integrity.
Restore an attested fixture against an independently retained current anchor
and repeat counterexamples with real backups; measure added per-command
latency, anchored throughput, unavailability, recovery time and operator
minutes. Then seek independent review of the specific mechanism before any
native/product capability. No operational conclusions established here.

**Dissent retained.** A custom VFS could cost more in trusted code and
maintenance than a dedicated, independently confined storage appliance with
an explicitly narrower threat model and qualified stock VFS. That is a
separate proposal, not a fallback. Every-command certification can also
impose unacceptable latency or availability cost; measure it. An explicit
future provisional-local mode would be a separate, nonauthoritative store
and policy with no default merge or egress, not an implicit outage downgrade.

## Five review passes

1. **Scope and source:** separated the parent design and review conditions
   from actual behavior; kept the implementation to test/docs.
2. **Authority and identity:** separate positive old-writer exclusion, exact
   stage/current enrollment and historical cryptographic identity; test wrong
   writer and no fresh anchor.
3. **Atomicity and visibility:** distinct durable truth from caller knowledge;
   no delayed response expands privileges, no provisional result enters
   normal visibility, no blind abort or second local commit.
4. **Adversarial recovery:** force unknown preparation, delayed delivery,
   conflicting successor, lost certification, rollback, and signed-enrollment
   mismatch; require zero fabricated outcomes on denial.
5. **Evidence and dissent:** report full finite graph plus unproved layers;
   retain real restart/SQLite/backup gates, narrow appliance alternative and
   explicit availability tradeoff.
