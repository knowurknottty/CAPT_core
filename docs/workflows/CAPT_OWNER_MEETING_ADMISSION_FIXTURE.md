# Owner meeting admission fixture (not product IPC)

This opt-in, in-process fixture composes the existing native peer verifier,
typed meeting service and dedicated encrypted scratch journal. It does not listen
on any socket, parse a wire request, open an active database, register tools or
use installed RuntimeService credentials.

- **Authentication:** A trusted local test host provides an accepted connected
  Unix stream (tests use actual kernel peer credentials), synthetic distinct
  operator and agent credentials, and one configured UID. Only the human token
  *and* exact kernel UID establish the configured ledger owner. Unknown peer,
  closed descriptor, wrong UID, agent token, wrong token or invalid host
  configuration fail before journal access. The context invalidates its service
  on exit. It is not a same-UID sandbox, proof of physical human presence,
  or a liveness test for the process on the other end of a descriptor.
- **Authorization:** The host supplies an immutable synthetic catalog bound to
  scope, ledger ID and owner. Convene resolves only a full allowlisted Council
  or Arena subject, not an ID alone. A fresh contribution must match one and
  only one grant bound to the exact ledger, historical subject, owner, meeting,
  artifact ID and digest; the existing service checks artifact expiry, size and
  meeting revision. No bytes are read or placed in the ledger by this fixture.
- **Receipts:** The existing journal's durable CAS and idempotency remain
  authoritative for this scratch instance. The original receipt may be
  recovered with the exact same request after reconnect under current peer
  authentication, even after artifact expiry. This is a record of a past
  admission, not new access; it carries no artifact bytes and is not portable
  proof for another ledger, an approval, a score, or execution authority.
  Fresh reuse of that expired artifact is denied. The host must not forward a
  receipt outside this fixture context.
- **Storage:** Trusted fresh scratch fixture only; reopening is limited by
  [ME-01](CAPT_INTERNAL_MEETING_V1.md). An untrusted marker is not authenticated
  preattachment. Wrong existing stores are not guaranteed untouched by the
  low-level reopening path.

Product remains **NO-GO**. Remaining gates include authenticated preattachment
and independently authorized provisioning, dedicated trusted human IPC with
connection lifecycle and credential custody, authoritative subject/artifact
resolvers with scoped content/retention enforcement, and a separately reviewed
receipt format and release decision. No live processes were registered.
