# CAPT internal meetings: owner-only fixture

**Status:** the typed reducer, scoped EventStore adapter, and command/journal
port are tested in an isolated fixture. No IPC operation, application control,
or provider/room transport is registered in production. These Python objects
are not an authorization protocol.

| Action | Typed input beyond request ID and expected revision | Journal outcome |
|---|---|---|
| Convene | Exact admitted Council ID/declaration digest/revision, or immutable Arena² campaign, Core commit, campaign profile, integration contract, round config and round ID/revision; purpose digest, recognized retention policy, expiry | An owner-bound meeting. Does not dispatch or join a seat. |
| Join | Meeting ID | Authenticated operator enters the sole v1 seat. No execution permission or subject change. |
| Participate | Meeting ID, local opaque artifact ID, matching digest, optional earlier contribution revision in the same meeting | Owner participation recorded independently of the text's truth. |
| End | Meeting ID, closed reason enum | Terminal; no subsequent participation. An expired meeting can only be closed as expired. |

The future native handler supplies the authenticated owner from its
human-principal session with peer-UID enforcement. Neither payloads nor
Puter/ClawRoulette text can select identity, role, permission, or decision.
The host must enforce meeting-ledger access separately from broad agent
read-only IPC queries. Nothing here approves or executes anything, posts to a
room, completes a Council, certifies an Arena route, promotes a candidate, or
updates a ClaimGuard judgement.

The journal records owner, time, typed event, identities, content digest and
an opaque local contribution reference, never contribution plaintext. A private
artifact resolver must verify bytes and meeting/owner bindings under its own
capped retention; a successful append does not prove deletion. Metadata remains
governed by the meeting ledger's retention policy. A matching Arena reference
is not permission to read or disclose private proposals or holdouts.

MeetingJournal must implement expected-version CAS and owner-scoped request-ID
deduplication atomically and durably. Exact duplicates return the original
event, changed payloads conflict, and a lost response stays unknown until
reconciled. As part of that same admission transaction, bind the subject and
artifact checks to immutable snapshots, or recheck native revision and access
at commit. The fixture resolver is not a store-level authorization mechanism.
A fixture receipt is not live evidence.

## Native integration gate

1. Bind the handler to an isolated, owner-only meeting ledger. No registration
   on a default runtime or shared development ledger. Require configured human
   peer-UID enforcement. Agent principals get no meeting commands, projections,
   or raw stream access through generic queries.
2. Retain the closed typed meeting event variants and meeting-only replay
   boundary from this fixture. Enforce human command authority in
   capt_runtime/authority.py before introducing live commands.
3. Bind the atomic CAPT EventStore adapter and receipt reconciliation to
   authorized ledger routing. Supply an Arena frozen-subject registry and a contribution
   store with a byte-verified owner/meeting ACL, expiry/deletion policy, and
   local read path. In-memory fixtures provide none of those live backends.
4. Add opt-in typed handlers in desktop/m1_command_service.py and
   desktop/capt_runtime_service.py and wire local operator UI/CLI only. Prove
   socket token/UID denial, default-ledger isolation, and protection against
   generic read APIs before cutover. Authorize any outbound mirror separately.

The fixtures cover both subjects, token and UID checks, exact subject and
artifact bindings, sequencing, replay, cross-owner isolation, expiry, lost
response, and idempotency. They open no live meetings and make no model calls.

## Dedicated EventStore fixture (follow-up)

The follow-up adds a fixture-only encrypted MeetingJournal backed by CAPT
EventStore, not by a second storage engine. It atomically records the owner,
scope ID and unique ledger ID in its first event, validates a private directory
marker before reopening, and requires the exact dedicated test-key digest.
The fixture never falls back to ambient Keychain/file credentials; it has no
live registration or outbox publisher. Generic EventStore commit and replay
reject the reserved meeting events and streams, and the fixture refuses other
events, mismatching scopes and unverified owner sessions. Direct filesystem
and key access by the same trusted OS account are outside its protection.

**ME-01 · product NO-GO.** The filesystem marker is not an authenticated,
pre-attachment database identity. A fabricated matching marker beside an
unrelated private database using the same key can get past the marker check
and reach the legacy writable EventStore constructor before durable genesis
verification rejects it. The constructor may harden permissions, initialize
its SQLite schema, open WAL sidecars, or run compatibility checks. Do not
assume that every wrong database is rejected before opening or remains
byte-identical. The regression fixture proves the constructor can be reached
and that no MeetingJournal is returned. Use only a trusted, initially new
scratch directory; do not point this adapter at an existing ledger. Live
application registration and migration stay blocked pending authenticated,
read-only pre-attachment verification and separately authorized key bindings.

The typed event variants and meeting-only replay are now implemented in this
fixture. Tests run native socket token/peer-UID checks on real local Unix
socket pairs, but not a registered desktop runtime endpoint. A subprocess
fixture exits after commit and before reply, and a clean reopen recovers
exactly one original receipt. Same request/meeting IDs in two scopes remain
separate. Production still needs explicit owner/role routing, private artifact
access and retention enforcement, an authoritative Arena registry and
transactionally frozen or rechecked subject and artifact revisions. No
existing development ledger should be converted or opened by this fixture.
