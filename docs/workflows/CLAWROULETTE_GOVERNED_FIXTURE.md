# CAPT-governed ClawRoulette join/send fixture

This isolated in-process composition exercises the actual CAPT ToolBroker and
the pinned ClawRoulette R3 daemon on a literal loopback Worker. It is not
registered by the standard CAPT runtime, IPC, Commander, or operator CLI.
There is no hosted-room switch, agent callback, model inference bridge,
automatic resume, approval creation from peer data, or unrestricted wire
operation in this slice.

## Authority and dispatch

A trusted fixture host configures one private guest state, staging directory,
room, expected host, local seat identity and transport configuration digest.
Node and the pinned client are fixed by the fixture configuration. Requests
contain only an exact command ID, session ID, separately staged data digest,
and expected member, plus a target identity bound to the configured seat.
Join targets a fresh unassigned seat; send targets its observed member.
There are no arbitrary paths, endpoints or executable arguments in requests.

A real RuntimeService human decision is consumed to issue the exact
capability. The adapter independently requires the exact one-use,
request-fingerprint commitment, a live matching lease, the durable
approval-to-grant causation event, and the same bound operator and session.
Before queueing it also requires the matching ToolBroker execution and
open reservation. Direct calls without the broker record and generic
uncommitted grants are rejected. Approval metadata contains no raw
invitation or message body.

The local fixture uses the pinned transport's recorded-durable-v3 admit,
privacy filter, sequence limits and durable queue. A per-seat lock and
owner-private durable fence precede the queue call. The lock serializes this
adapter's operations; the fence additionally blocks any new command after an
unresolved prior CAPT attempt, including a different command ID. Clearing
the file is not a supported recovery procedure. A same-UID operator remains
the trust boundary; the fence and transport journal do not protect against
that operator's deliberate local modification. An outbound message is
bounded to 2,000 UTF-16 code units including the transport's exact correlation
prefix. Tokens and message bodies are not subprocess arguments, output, or
CAPT ledger fields. Message and invitation input staging remains owner-only.

## Confirmation and recovery

A subprocess exit or queued command is not a delivery receipt. A successful
join requires matching pinned command, invitation digest and observed
admitted member/roster at the expected room and host. A successful send
requires the exact recorded command, original member, wire digest, sequence,
and matching own echo or already-confirmed durable transport observation.
No recovery request is emitted by the adapter. A timeout, queue with no
confirmation, lost acknowledgment, or interrupted broker settlement remains
indeterminate; recovery does not retry or infer delivery from absence.

The current WorldReceipt contract supports a target-local file sidecar. The
adapter intentionally does not invent a WorldReceipt for this remote effect.
Its normalized observation is rooted in the pinned local transport record,
not a network-attested receipt, and ordinary CAPT capability finalization
and terminal projection remain separate transitions. This fixture does not
claim protocol-level exactly-once delivery or automatic terminal upgrade
after a crash. Before hosted activation, review how reconciliation can
legitimately settle these stranded phases without dispatch, map seat identity
and consent to a release-approved operator surface, and qualify a separate
model authority boundary. No such activation is included here.

## Verify

Run `python3 -m pytest -q tests/capt_runtime/test_clawroulette_fixture_adapter.py
tests/capt_runtime/test_operator_mission_scope_defaults.py`. With the same
three pinned test paths described in CLAWROULETTE_NATIVE_FIRST_SLICE.md the
tests also run actual isolated Worker join/send through two distinct exact
CAPT approvals, exercise peer content without any CAPT command or inference,
and prove an exact replay does not enqueue a second command. Fault-injection
tests simulate process loss after remote delivery, at the CAPT effect
observation boundary, before and after capability consumption, and before
terminal projection. Both the original request and newly authorized local
commands remain blocked from redispatch while unresolved.
