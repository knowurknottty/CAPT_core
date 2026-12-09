# From authenticated genesis to writable EventStore

**R1 design only; no activation authority.** Source baseline
`90f6926e70592486f361a754b89eca542e010668`. First implementation target: a new
internal-meeting scratch ledger under the exact tested appliance profile.
Existing development remains on its current route, unchanged. New production
and per-project ledgers each need their own separately enrolled bindings; they
do not inherit a meeting grant. No provider policy, budget, routing or external
effect authority follows from opening any ledger.

## 1. What the source proves, and where it stops

| Baseline source | Fact at this revision | Not proved |
|---|---|---|
| [#264 provisioning](../../capt_runtime/ledger_provisioning_fixture.py#L183-L264) | Exclusive root, authenticated descriptor/marker and immutable SQLite genesis bytes, with a caller-retained pin; no pathname is passed to SQLite. | Writable open, ongoing append integrity, file replacement or backup recovery against a freshness anchor. Genesis table/image is not an EventStore database. |
| [#262 meeting store](../../capt_runtime/meeting_event_store.py#L209-L310) | Dedicated meeting fixture uses a bound EventStore and owner/envelope checks; dispatch is disabled. | Descriptor-preserving writable SQLite attachment. The fixture calls the pathname constructor. |
| [EventStore](../../capt_runtime/store.py#L140-L176) and [key resolution](../../capt_runtime/state_security.py#L141-L170) | The default constructor obtains keying by pathname, opens SQLite on a string, hardens permissions, installs WAL/schema and may migrate plaintext. | Appropriate new-ledger trust boundary. Calling this constructor after a successful #264 check would reintroduce path resolution, ambient key and first-write risk. |

**Do not wire together #264 and #262 by checking a path and then reopening it.**
Checks before and after a pathname-based connection are useful diagnostics,
not proof that SQLite made no wrong-file reads or writes between them.
`/dev/fd`, `/proc/self/fd`, basename fallback, `chdir`, URI `mode=rw` and
`immutable=1` are not substitutes: SQLite has its own path/open and sidecar
lifecycle, and immutable SQLite mode is not writable.

## 2. Authority and enrollment

The only bridge entry point is an internal, narrow RuntimeService store
factory, proposed as `open_proven_store(binding_ref, admission)`. Neither
argument is a path, SQLite URI, raw database connection or supplied SQL.
RuntimeService authenticates the principal and loads the signed registry entry
by exact canonical selector; roles or a default workspace never infer it.
The signed, versioned registry is out-of-root and administrator-controlled
with a separately trusted verification key. A writer cannot amend its own
entry, restore policy or anchor. Minimum registry entry:

* canonical `domain + ledger_id + instance_id` and approved owner/service
  identity; exact permitted command/stream prefixes, schema/profile and quotas;
* filesystem appliance identity, expected parent/root/main/marker descriptor
  identities and ancestry/permission profile, genesis attestation digest;
* explicitly pinned cryptographic algorithm, key handle and version, anchor
  identity/key and recovery policy; registry revision, status, policy expiry
  and expected prior revision.

Use distinct writer accounts or enforced OS sandbox boundaries for the
mutually untrusted security domains, plus exclusive writer leases per instance.
Separate file names under one general-purpose UID are not isolation. A broker
or locally protected keystore releases only the explicitly enrolled per-instance
handle to the exact operating identity. No secret bytes in subprocess env,
argv, registry, fixtures, manifests, telemetry or backups; no default key,
automatic key generation on attach, or ambient legacy fallback. Use domain
separation for event AEAD (domain/ledger/instance/schema/table/column/stable row
coordinates), genesis authentication, backup encryption and evidence signing.
Keep key family identity and key version explicit. V1 has no online rotation:
revocation fences the writer; replacement requires a reviewable new instance
and signed continuity/re-enrollment record. For historical verification,
separate read-only recovery privilege from active write authorization.

Enrollment follows **prepare → authenticate image → retain external binding →
enable**. Provision only a fresh root. Compute the canonical EventStore-
compatible initial image from vetted schema in disposable memory, with an
application ID/schema manifest and a signed genesis event binding identity,
source and policy. Treat the tested #264 synthetic image as reference evidence;
never mutate or promote it into a live database. The successor root needs its
own #264-style issuance and independent pin before first writable SQL. Validate
bounded schema/format, row protection and genesis in an isolated read-only
parser with extension loading off and trusted schema off, before handing its
files to a writer. The original image hash identifies genesis only, not the
future live database. Subsequent startup verifies the authenticated ancestry
and externally anchored head, not equality with pristine DB bytes.

## 3. Preserve descriptor identity through the whole SQLite lifetime

**Selected first proof:** one dedicated store helper, one lock owner/writer,
one local filesystem/profile. Prototype a SQLite VFS selected explicitly for
this connection, keyed to a one-use broker admission. The responsibility is
not just checking inode numbers. The helper retains the independently pinned
root descriptor and passes the exact validated, held main descriptor into the
VFS `xOpen` path. A read-only descriptor cannot be silently upgraded. After
registry/key/root checks, the broker may acquire an existing-only
`O_RDWR | O_NOFOLLOW` file descriptor through the pinned root, without
`O_CREAT`, truncation or SQL. While the original read descriptor remains held,
compare exact identity and permissions, and authenticate the admitted contents
through the very descriptor the pager will use under the exclusive fence.
That descriptor is capability-held, not writable SQLite admission, until all
checks succeed. Denials close both handles without writes. Main pager reads,
writes, locks, truncates and syncs then act on the admitted descriptor. SQLite gets a canonical non-user-controlled logical filename;
`xFullPathname` cannot lead to native pathname resolution. All VFS pathname
operations (`xOpen`, `xAccess`, `xDelete`) are implemented/capability-bound
together, including sync and file control; do not fall through to the stock
VFS for privileged back doors. Admission failure, unsupported flags/profile,
root mismatch, missing file or no read/write capability deny without repair.

First profile: **rollback journal, no WAL/SHM, no multi-database attach**,
single writer, in-memory temporary structures, bounded backup. Sidecar names
are distinguished by SQLite open flags and allowlisted by logical store token.
Create an expected journal only through the pinned immediate root using
exclusive/no-follow operations and private mode; check type, owner, mode,
single-link status, expected role, and relationship to the specific writer
episode. Main database open is existing-only, no `CREATE`; reject links,
devices, unexpected files, cross-directory movement, native pathname fallback
and external locking bypass. If pre-existing journal identity/provenance cannot
be backed by the writer episode and trusted recovery protocol, hold; do not
open or delete it by name. Reads, sidecar operations and cleanup must never
target outside the held root; changed names stop or quarantine the binding,
never re-resolve and retry. Holding an inode does not prove it remains the
registry's named file. Revalidate names against the held main/root at entry and
before acknowledgement; continuous exclusion from renames/mount changes
comes from service-account/root-management isolation, with privileged
mutations fenced by the same enrollment lifecycle. Treat a privileged
filesystem/kernel owner compromise as outside the threat model.

Do not implement a Linux-only locking shortcut on macOS. Demonstrate supported
locking, short I/O behavior, full file and directory sync, recovery and
platform filesystem semantics against the pinned SQLite version/build.
Reject unsupported local filesystems, shared/network volumes and
unqualified ACLs. Enable SQLite defensive configuration, deny
`ATTACH`/`DETACH`, user-defined schema changes/PRAGMAs and arbitrary SQL in
admitted workflows; constrain SQLite authorizer, key access and extension
loading. Maintain write confinement even when a malformed DB parses.
WAL is a later separate review: pin and test every WAL/SHM open, lock, mapping,
checkpoint and recovery, including incoming untrusted sidecars. If the VFS
cannot preserve correctness and identity under supported fault tests, stop.
An alternative dedicated OS-isolation appliance with enforceable no-rename
paths is a different, narrower threat model and new proposal, not an
automatic fallback.

Refactor future EventStore integration around an injected *already admitted*
connection/protector and a fixed new-ledger schema contract. Preserve old
path-based constructor and legacy reads exactly; never feed it a new ledger
path. Separate explicit offline schema-change authority. Append-only means
authorized event rows cannot be UPDATE/DELETEd or replaced; mutable
aggregate/outbox tables are typed projections of the anchored event stream
and separately audited. No direct public connection, repeatable raw
SQL capability or provider authority. A private meeting writer cannot
bypass its reducer, stream binding, limits or local-only egress policy.

## 4. Make acknowledgement and recovery depend on an independent head

A local hash chain detects inconsistency relative to a *trusted* chain head.
An attacker can replace a self-contained DB with an old valid image. Require a
separately administered non-rollback trust store, not a second file on the
same disk. It retains signed, monotonic transitions scoped to the registered
instance and policy revision, supporting compare-and-set on expected prior
head, writer fencing generation and at most one pending intent. Minimum head:
instance/genesis identity, policy revision, monotonically increasing epoch and
sequence, chain digest, authorized writer generation, previous anchor
receipt digest. A freshly verified response from the anchor covers the current
head (e.g. against a challenge); a stale offline signature proves a historical
checkpoint, not latestness.

1. Acquire exclusive writer lease and obtain current signed head. Scan and
   authenticate the admitted EventStore snapshot, checking chain, row identity
   and projections; require identity/head equality or enter recovery. Before
   executing a write, persist an independent `PREPARED` intent binding
   expected prior head, exact command and replay/idempotency digest, expected
   logical effects and predicted next head (or an unambiguous deterministic
   replay specification), writer generation, durable episode ID and allowed
   journal role. Prefer narrow fixed schema/commands in the first proof.
2. Commit through the qualified descriptor-bound SQLite profile; flush the
   transaction under the tested durability policy. Recompute result/head from
   committed evidence, verify it meets the intent, and finalize the anchor via
   idempotent compare-and-set on the same intent and prior head. No outbox
   release or user-success receipt until terminal anchor receipt. The anchor
   operation is not one atomic transaction with SQLite. The window between
   them is a deliberately recoverable or fenced intermediary state.
3. Recovery after process death reacquires a fenced recovery grant without a
   normal writer lease. Do not trust a `-journal` filename or magic bytes. A
   helper-owned outside-root episode record must have durably recorded the journal
   object identity and phase before any SQLite write could make the journal
   hot or mutate the main database. If this metadata publication fails,
   deny journal writes and keep the main DB untouched. Admit only that
   object through the pinned VFS during isolated recovery; otherwise
   quarantine. Safe recovery cannot restore an unrelated database or lower
   the external head. Unchanged clean head and confirmed absence of commit
   can yield an explicit, signed abort (not merely a timeout); the one
   expected committed candidate can be finalized once after verification.
   Missing proof, mismatch, unreliable anchor, broken lease, conflicting valid
   descendants, or advanced external head enter a fail-closed hold. No blind
   retry, write-amplifying reissue, or rollback through error handling.

| Evidence after restart | Allowed status |
|---|---|
| External finalized head equals authenticated local head; expected receipt available | Recover idempotent acknowledgement. |
| Pending intent; local exactly matches independently specified committed successor | Finalize that intent once; no SQL redispatch. |
| Pending intent; prior head recovered and an authorized verification proves no commit | Mark abort; a new command requires ordinary authority. |
| Local behind a finalized head; forged candidate; ambiguous journal or competing successor | Quarantine. Verified restore or operator resolution; never call success. |
| Anchor unavailable/stale or lease not independently fenced | No writable attach or release. Historical read-only evidence may be clearly time-labelled. |

A single service-owned lease must not become stale-writer permission when
ownership changes; require positive fencing of the prior OS writer before
unblocking new physical writes. The public partner may see a stale read-only
receipt, never a claim of current consistency from an offline check.

## 5. Backup, restore and independently verifiable evidence

Create a transaction-consistent snapshot with SQLite's Backup API via the
admitted source connection into a new isolated, descriptor-bound destination.
Bind to and independently verify one anchored head: either hold the writer
fence for the snapshot or prove the snapshot contains the attested sequence
despite concurrent activity. Never copy just the main file during writes, nor
blindly copy live WAL/journal files. Verify against the pinned checkpoint and
replay projection policy; encrypt sensitive payloads under separate backup
authority. Retain signed backup manifest with instance/epoch, sequence/head,
checkpoint receipt digest, byte digest/size/format, schema/source/recovery
profile and source/destination scope identifiers. Restrict disclosure of
paths/device identities/private rows, and verify backups by real restore
exercise, not creation alone.

Do not restore in place or reset freshness. Stage a fresh root under change
control; check manifest, byte/authentication and owner/ACL conditions against
current known anchor. A backup strictly behind the latest finalized head
serves as historical evidence only until authenticated continuation gets it
to that head. Equal head restore requires writer fencing, independent approval
and a signed re-enrollment linking expected old and new filesystem and
instance identities, verified content and prior/next registry/anchor revisions.
Depending on policy, prefer a *new instance* with explicitly recorded
continuity, never two live writers for one instance. Restored historical
ciphertext may be replayed only under its original identity to verify it;
do not relabel it as new-instance ciphertext. Read-only fork/forensic copies
are marked in their own namespace, do not become writers and cannot inherit
non-data approvals, pending external effects, or expense authority.

For portability, issue a versioned signed evidence bundle: schema/profile and
reviewed source digests, redacted domain/instance identifier, logical evidence
and command commitments, anchor receipt chain, event count and interval,
hardware/OS identity assertions only when needed and authorized, exact fixture
failure class and recovery verdict. Full private verifier input includes
necessary bytes and decryption authority; public exports hold signed
commitments, not raw DB, absolute paths, private actor IDs, credentials or
weak bare digests of low-entropy private payloads. A verifier with public
keys can check attribution and salted/scoped commitments as authorized, not
derive confidential content or guarantee freshness from a historical bundle.
Export negative, invalid and unresolved outcomes distinctly; never allow a
portable package to masquerade as a new dispatch grant or a release.

## 6. Gates in order (all unimplemented here)

1. **Admission, no network:** local synthetic descriptor/FD VFS proof on the
   exact deployment OS/SQLite/filesystem, including slow hooks for root/DB
   swaps between validate and xOpen; independent syscall trace or equivalent
   descriptor audit verifies no wrong inode writes/deletes, no native fallback
   and no chmod of hostile targets. Test links, parent moves, alternate names,
   ACLs, stale writer, mount swaps, forbidden flags, profiling reads and
   locked SQLite negotiation. Fail without DB writes on wrong identity/key.
2. **SQLite fidelity:** preserve authoritative event/stream ordering,
   transactions/dispatch-disabled policy, old-schema/replay behavior and
   cross-namespace denial. Run SQLite/VFS lock, sync, crash and consistency
   corpus. Include disk full, short I/O, thread/process death at every commit
   boundary, journal tamper and rejected hot-journal provenance. Only exact
   expected effects may recover. Testing process kill alone is not power-cut
   proof.
3. **Independent freshness and outage:** synthetic separately owned registry/
   anchor; real duplicate/forked writers and stale leases, anchor outage,
   copied older same-instance valid DB, clock regress, lease/intent loss,
   anchor finalization acknowledgement loss and restoration vs expected
   digest. Demonstrate never acknowledging uncertified success, emitting
   duplicates or reaching another ledger. Publish intended availability cost.
4. **Portable proof and backup:** independently reproduce known-good golden
   bundles plus wrong signer/instance/digest, replayed historical receipt,
   invented provider grant, partial backup, old snapshot, and authorized
   staged restore. Record recovery time and operator workload. Verify public
   exports cannot disclose protected values or turn into write authority.
5. **Before product IPC:** pinned source and build digests, independently
   reviewed exact mechanism, proven separation of service/storage/key roles,
   dedicated installation/revocation/recovery plan, explicit release for
   exact domain and retained external checkpoint. Keep no provider/outbox
   behavior in internal meeting lanes and treat existing development/active
   production as untouched. Fail closed until all gates and approval exist.

## Five review passes

1. **Source/compatibility:** distinguished #264 immutable genesis and #262
   fixture from pathname-based product constructor; default path unchanged.
2. **Filesystem/hostile inputs:** replaced check-and-reopen and fd-link
   short cuts with retained actual IO descriptors, fixed journal profile,
   sidecar provenance and explicit OS/root trust limits.
3. **Cryptographic authority:** made registry, key and anchor independently
   authorized; denied ambient fallback and marked epoch/rotation unproved.
4. **Failure ordering:** separated local commit and external certification,
   enumerated independent intent/ACK recovery, and fenced ambiguous outcomes.
5. **Evidence and release:** distinguished portable historical proof from
   authorization/latestness, restore from rollback, and design from any
   tested, deployed or product claim.

Primary references: [SQLite VFS interface](https://sqlite.org/c3ref/vfs.html),
[SQLite VFS file methods](https://sqlite.org/c3ref/io_methods.html),
[rollback journal and locking](https://sqlite.org/lockingv3.html),
[Online Backup API](https://sqlite.org/backup.html).
