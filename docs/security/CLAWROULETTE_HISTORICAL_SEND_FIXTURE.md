# Historical ClawRoulette send evidence (R3 fixture)

**Read only; no recovery authority.** This operator-local fixture supports
explicit send only, on an already admitted guest seat at a literal loopback
R3 endpoint. It has no production CLI/IPC, no model/provider routes, and no
function that issues a receipt request, starts a daemon, enqueues, retries,
consumes a lease, or changes a CAPT projection.

The trusted harness captures an anchor before dispatch under a quiescent seat:
original request commitment and its typed room/endpoint/config/seat/command/
member/byte-digest binding, operator, expected CAPT execution ID, private state
directory and SQLite file identities, current eligible local membership, and
journal event cursor. This module does not persist or attest the anchor; do
not reconstruct it after interruption or accept a peer-supplied replacement.
The fixture can pass a trusted preexisting anchor to a fresh process. The
current cap on use requires an exact owner-private fence and read-only
CAPT projection. No authenticated production storage for anchors exists here.

- **corroborated own_echo:** Original confirmed send row with the exact
  member, byte digest and no reply, one matching local send intent after the
  captured journal cursor, then a matching post-intent echo with same room,
  member, command ID, sequence, and wire text.
- **corroborated durable_lookup:** Same original binding and position, exact
  post-intent positive historical lookup event, reconciled send detail, and a
  distinct matching confirmed lookup command for the same member and target.
  The pinned client validates the returned full frame before this write but
  stores only a reduced receipt; the result is local corroboration, never
  a remotely attested receipt or an exact-once claim.
- **no_proof:** Missing native execution or dispatch evidence, missing fence
  or exact intent, absent or not-positive transport records, or only a replay
  or redacted echo that cannot corroborate exact bytes. A negative lookup does
  not establish no delivery.
- **conflict:** Wrong file/seat/route/fence/fingerprint or inconsistent
  historical data. Unavailable or unsafe integrity inputs also fail closed.
- **already_settled:** Exact native CAPT execution is already settled; no
  reassessment, replay, transfer of authority or new native receipt.

The read-only connection opens only the pinned owner-private rollback-journal
SQLite database. The checks do not secure same-UID races, prove a complete
journal or prevent in-place same-inode rollback. They are not a production
sandbox or replacement for independent journal provenance.

Unresolved by design: never-captured anchors, an effect interrupted before
local durable evidence, confirmation only visible as redacted content or
replay, ambiguous historical lookup, join/resume, replacement-seat recovery,
and all cases requiring atomic settlement across native consumption and
terminal projection. Even a positive result before observation, before
consumption, or after partial native settlement does not tell the reader which
native state transitions remain safe; the future authorized reconciliation
hook must bind the original reservation and inspect durable CAPT facts without
resend. Existing indeterminate executions stay sealed.

Validation separates a real local R3 own-echo before native observation from
the interruption fixture, where a fresh Python process reopens the CAPT and
synthetic R3 journals after a simulated crash. This makes no claim that the
hosted transport or a real daemon restart was exercised across a crash.
