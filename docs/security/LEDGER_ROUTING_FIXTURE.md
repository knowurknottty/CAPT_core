# CAPT ledger separation fixture

**Status: fixture only.** This introduces no runtime/IPC route, installer,
provider capability, live datastore switch, or migration. It does not verify
production key isolation or grant an audience permission to use a production
ledger. The existing development path stays where it is.

## Contract and threat boundary

- Operator-owned fixture setup registers immutable `namespace → (ledger_id,
  audience)` records up front. Use distinct trusted IDs for development,
  internal meetings, production and each project. The identifiers are not user
  paths. Exact route and audience are mandatory; failures do not fall back.
- The fixture creates empty EventStores only, under its fresh private scratch
  directory; it takes no existing ledger path. It rejects unsafe path aliases,
  replaced storage identities, symbolic links and hard links on database and
  preexisting SQLite sidecar paths during selection. This is a local invariant
  check, not a race-proof security boundary against hostile same-UID processes.
  Do not expose store handles to untrusted callers.
- Fixture audiences are trusted inputs from the test harness, not browser or
  IPC credentials. The harness must inject a new ephemeral key via
  `CAPT_STATE_KEY_B64` before creating any store; never pass a production key
  or let this fixture select the default Keychain/file key. Separate fixture
  databases share this test key, so storage separation is **not** key separation.
- EventStore commits events, aggregate state, idempotency and outbox together
  per database. Sequence numbers, ids and idempotency keys are local to that
  database. Prefix digest is not ledger identity: legacy stores share genesis
  and chain event IDs with payload digests. An exported event reference binds
  the trusted source ledger ID to source sequence, event ID, prefix digest,
  and payload digest. Source verification independently rechecks the reference;
  this generates no destination record or grant and does not transfer source
  visibility. The fixture has no receipt import/copy/dispatch API.

## Release gates

1. **Inventory before cutover.** Resolve existing Node manifest and local
   RuntimeService entrypoints under the authorized operator identity. Capture a
   consistent read-only backup including WAL under the proper procedure;
   capture per-ledger pinned IDs, verified head/prefix, versions and policy
   digests. No schema-opening, chmod, re-encrypting or copying historical
   development events in the new router. Do not recreate existing grants or
   resume unresolved operations across stores. Delay switch for affected
   missions until outbox/reservations are reconciled.
2. **Isolate whole compositions, not just runtime.db.** Assign trusted
   registry and credential audience at startup, check namespace and credential
   before making any paths visible, pin route identities, separate Unix
   sockets, principals, keys and quotas, and give each composition separate
   SQLite journals, memory and memory-policy files, Cloudflare usage and
   artifact spool; audit every other external sidecar for accidental sharing.
   Use audited race-safe path/open handling and reject same inode, missing
   source, or identity drift rather than using the legacy store. Review
   encrypted format/version and per-ledger AAD domain for new stores without
   changing legacy key or ciphertext. Existing checkpoint manifests remain
   historical; any new signed namespace manifest must bind chain, checkpoint,
   policy and independent storage/credential identity.
3. **Cross-ledger claims.** Allow only explicitly authorized reads of the
   source with exact provenance. For a future portable receipt add type/schema,
   checkpoint/manifest digest, receipt/artifact digest, party and audience
   binding. A destination may record a distinct observation with that reference
   only through RuntimeService. Never copy source approvals, capabilities,
   leases, reservations, idempotency, outbox, or projections into an
   authoritative destination namespace. No automatic union query.
4. **Rollout and rollback.** Start new workloads in new empty stores only.
   Keep development's old ledger and paths authoritative for existing
   workloads. On any failure stop accepting new operations in the affected
   namespace, preserve that namespace for audit and separately authorized
   recovery, and leave unrelated routing unchanged. Disable the route without
   silently replaying queued operations or reversing/merging event streams.
5. **Acceptance before prod.** Run fixture isolation, auth-denial, reference
   tamper, same-ID/independent history, crash/rollback, WAL backup/checkpoint
   consistency, source-unavailable, and installation/restart tests. Validate
   metadata/writable-path isolation and broad operator functionality via audited
   staging, with no automatic live or provider dispatch during testing.

## Synthetic check

`CAPT_BENCH_LEDGER=1 python3 -m pytest -q -s tests/capt_runtime/test_ledger_routing.py`

Warm single-process sample: five namespaces of 300 mission events each versus
1,500 in one mixed store; 25 warm-up pairs, 200 alternating timed pairs,
asserting identical selected data. Baseline aggregate listing scans all rows
then selects the same prefix in Python; indexed stream does a single stream
lookup in either topology. Values below are local p50/p95 ms, then mixed:

| Query | Isolated | Mixed |
|---|---:|---:|
| Aggregate scan | 0.1292 / 0.1418 | 0.5949 / 0.6303 |
| Indexed stream | 0.0272 / 0.0283 | 0.0272 / 0.0283 |

This demonstrates less work for an existing scan-shaped query, not an inherent
speedup over a mixed schema with a suitable namespace index. It does not
quantify production load, concurrent writes, cold cache, WAL growth, replay,
or checkpoint timings. Benchmark these separately before operational rollout.
