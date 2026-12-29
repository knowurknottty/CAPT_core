# Manhattan engineering sequence — operator-confirmed 2026-12-29

This is engineering direction, not an experimental grant, migration approval,
or a scientific pre-registration change. R0 qualification remains on its own
frozen candidate; P1a/P1b/P2 live authority remains NO-GO.

## P1a — existing RuntimeService/EventStore lifecycle first

1. Preserve the exact signed manifest, source commitments, independent task
   and checker custody, distinct service/driver identity, and running build
   pins. Pure source predicates do not establish host custody.
2. Derive requests from authoritative settled artifacts and exact task text;
   bind prompt/request bytes at dispatch, with no caller-written projection.
3. Seal start before dispatch; observe transport-owned response; durably
   retain complete visible output. A completed wire pending verification is
   not an indeterminate provider send, nor a succeeded call. Recovery policy
   2 preserves it and its liability; historical policy 1 remains replayable.
4. Validate with the reviewed tokenizer/validator, persist the artifact,
   authenticate the distinct public checker and record its exact response.
   Only after that chain may work become a parent source. Finalizers require
   validation but no public check. A checker/tokenizer fault is local, not
   model failure or permission to resend.
5. Enforce signed attempt IDs, the first-reservation 24-hour window,
   account-wide conservation and exact provider-zero proof; no caller
   assertion of zero or fresh-grant reset. Single isolated owner and crash
   witnesses are required. Complete offline integration and independently
   reviewed isolated-host qualification before any live request.

## P1b — matched candidate benchmark (not a second study)

Compare a compact phase projection over the existing CAPT EventStore with a
SynGold-backed candidate on identical synthetic, non-scientific fixtures,
same hardware, durability settings, process identity, concurrency, payload
sizes, event counts, storage and crash schedules. Do not install either into
live state. Preserve the original implementation as a baseline. Quantify
cold/warm writes (median, p95, p99 and end-of-run), end-to-end duration,
source and artifact bytes, memory, disk growth, replay/recovery latency,
write amplification, and interrupted-append outcomes. Repeat runs; publish all
failures/skips and actual commands. Equalized durability is mandatory: no
comparing synchronized writes against unsynchronized writes.

Acceptance is semantic before performance: exact approved call census,
immutable commitments, one consumed approval, no unauthorized dispatch,
no lost/duplicated liability, no ambiguity refund, no replay/resend,
same artifact/checker eligibility and phase dispositions, same signed time
and account ceilings. Replay one event trace through both projections, and
require the same logical receipts and dispositions. Any divergent result
blocks migration. A different internal event encoding is permitted only
with a documented, lossless mapping of authoritative facts.

## P2 — measured architecture selection

Use P1b evidence and a 6,840-call synthetic workload representing the
preregistered main-study scale. Target average write time at most 35 ms,
including near-end-of-ledger performance, and measure restart time rather
than assuming it. Set a concrete restart threshold with the operator before
the architecture decision; the reviewer described a restart in minutes,
not an exact number. Include a sustained burst and crash/recovery so a fast
steady-state microbenchmark cannot hide a failure mode. Use provably
equivalent governance, accounting and recovery guarantees. Otherwise defer
or narrow the run; no deadline waiver and no silently changed study.

SynGold local source d9ebdfce940d854b04c753bb4aba1403288935a3 was inspected
read-only. Its append-only locked ledger is a candidate, not an accepted
backend; full cold replay, differing contracts and account/receipt semantics
require comparative evidence. No deployment, migration or model call is
authorized here.
