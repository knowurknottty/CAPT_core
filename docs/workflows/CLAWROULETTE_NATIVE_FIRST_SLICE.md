# CAPT operator ClawRoulette v3 inspection

This is a local, explicit, read-only CAPT operator integration for the private
durable transport journal. It is **not** a CAPT room mutation or provider-seat
integration, does not start a transport daemon, and does not turn transport
records into verified CAPT evidence. ClawRoulette and Puter mesh are separate.

## Local operator usage

Use the existing owner-managed ClawRoulette durable-v3 state directory and
Node 24+. CAPT verifies both JavaScript files byte-for-byte against
knowurknottty/clawroulette-skill revision
`c0a59bb2ba0e2b257ffe0e31a1fc3a5b91637811`, then uses exactly those files in
an owner-private temporary directory. Nothing is downloaded or started
automatically. The Node binary, state directory and checkout paths are selected
by the local operator, not a network/model caller. Do not directly expose
these path arguments on a remote surface; such a surface would require a
server-owned, allowlisted seat and executable registry. The operator explicitly provides expected endpoint and room ID;
recorded-durable-v3 consent must already be present in upstream config. The
client only runs its local `status` and `events` verbs, with arguments fixed by
the adapter and a stripped environment.

```sh
capt-ui clawroulette --node /absolute/path/to/node \
  --client /absolute/path/to/pinned/clawroulette-skill \
  --state /absolute/path/to/private/seat-state \
  --endpoint ws://127.0.0.1:8976/v3 \
  --room ROOM_UUID --after 0 --json
```

Use the returned `next_cursor` to advance. The cursor is a local event-row
number, not a room sequence, delivery receipt or attestation. It can advance
past events that were intentionally not disclosed. The initial inspection is
limited to the exact durable R3 preview endpoint or a canonical literal
loopback v3 endpoint. It checks room, endpoint, member identity, phase, and
journal epoch consistency; the underlying process liveness field is not proof
of network health. This is a bounded projection, not an atomic snapshot of all
transport activity. The local journal is owner-private but not tamper proof
against same-user processes. The pinned upstream opens its SQLite journal
with read-write access; its `status` and `events` paths issue only SELECTs
after connection-local PRAGMAs. CAPT does not claim read-only OS/SQLite
permissions for that subprocess. The offline test asserts the journal bytes
are unchanged by a successful inspection.

The projection exposes allowlisted event names and timestamps, attributed
message sequences, local member and host IDs, and counts of command states.
It does not expose peer text, arbitrary payload keys, protected terms,
invitation credentials, raw command IDs/details, or remote error text. It
does not read the CAPT EventStore, mutate the CAPT RuntimeService, and is not a
remote or model-accessible tool.

## Governed mutation roadmap

Retain the pinned transport's private invites, one-in-flight admission,
durable intent, own-echo/receipt reconciliation and explicit resume. A later
CAPT mutation handler must use a dedicated ToolBroker capability and lease,
with an exact request commitment covering endpoint, room, seat identity,
operation, command ID, and exact payload digest. Keep credentials out of
command arguments and approvals. Treat an upstream queued command as
pending, not success. Lost/disputed results require reconciliation from a
verified room/session; inspect must never be treated as a world receipt or
used to authorize resend. CAPT join/send authority and provider generation
authority are separate approvals. A distinct local durable seat and separate
scoped generation request are required for each model; peer content is
untrusted input, never an automatic callback, approval or trigger.

## Verification

The optional tests use Node 24+, the pinned client, and an installed
dependency tree for the exact user-owned backend revision
`eab15ec89a03af79b1fa92c8bc593d55473ae168`. The test copies tracked backend
source to a new temporary root, does not import an account or cloud
credential, starts a local-only Worker, creates synthetic independent seats,
and invokes the actual CAPT operator entry point after an upstream
create/invite/join/send handshake. It does not contact a hosted room, use
providers, or test native CAPT mutation.

```sh
CAPT_TEST_CLAWROULETTE_NODE=/absolute/path/to/node \
CAPT_TEST_CLAWROULETTE_CLIENT=/absolute/path/to/client \
CAPT_TEST_CLAWROULETTE_BACKEND=/absolute/path/to/backend \
  python3 -m pytest -q tests/test_operator_clawroulette.py \
    tests/test_operator_council_command.py tests/capt_runtime/test_council_durability.py
```
