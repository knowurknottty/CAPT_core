# Provider evidence conservation R1 (Core main candidate)

This is an additive Core repair, not an external billing reconciliation, live
installation, change to provider credentials, or authorization to dispatch.
No experimental branch is merged here. Historical events are untouched.

## Implemented

- The governed desktop provider host records encrypted, attempt-indexed
  observations in an additive local SQLite projection. A projection
  observation is accepted only on the current durable physical request and
  its corresponding boundary. Observations cannot regress and cannot
  overwrite completed usage. A process crash before observation can leave
  an unmatched authoritative request; queries count that as unobserved, not
  free. The projection is deliberately **not** a chain event, settlement,
  independent verification, or replay permission. Query via
  `{"op":"provider_attempt_usage","driverRunId":"dr-..."}`.
- OpenRouter generation identifiers matching the bounded canonical
  `gen-...` form can be recorded from the response header before reading
  the body and from the parsed body. Conflicting canonical header and body
  identifiers produce a failed call and a conflict marker but retain the
  reported usage; no billing join is verified. Unsupported ID forms remain
  unknown. No arbitrary header, message, raw error, credential, or body
  content is copied into the diagnostic projection.
- Available response bytes are read incrementally with HTTPResponse.read1
  (with the existing overall deadline); the latest observed byte count and
  rolling prefix SHA-256 are persisted before reading further. A bounded
  response size covers existing binary-image base64 limits. A premature
  Content-Length EOF fails. The projection **does not save partial response
  text**. Prefix hashes are evidence of observation, not retrievable text.
- A completed provider receipt has separate `runResourceUsage` alongside
  legacy session `resourceUsage`. Known reported amounts and unknown
  attempt counts are distinguishable. Session governor also exposes
  `physicalRequestsWithoutUsage`; neither field enforces an unknown-cost
  reserve or an approval-specific spend ceiling. No provider billing
  confirmation is inferred from reported cost or a generation ID.
- DriverRunStateChanged uses CAPT's service clock for occurredAt instead of
  the enclosing approval/command issuance time. Ledger sequence remains the
  authoritative ordering, particularly if wall-clock time regresses.
- Candidate v2 structural validity is unchanged. Prefix-only selection is
  surfaced as `selectionEvidence.numericPrefixSelected` with
  `selectionQualityVerified: false`. A ranked listing can legitimately pick
  its prefix; rejecting that pattern is trivial to game by renumbering.
  Independent comparative selection requires a separate versioned protocol.

## Remaining work (do not close the audit)

1. **Partial text**: use a narrow allowlisted OpenRouter SSE path with
   incremental **visible output** quarantine, exact request binding,
   finish/usage/identity records, independently governed evidence ingestion
   and strict size/retention/secret handling. Do not persist indiscriminate
   provider error bodies or tool data. In particular, do not introduce a
   raw response archive into the diagnostic table. Current requests still
   use nonstream JSON. The provider can buffer the entire response on its
   side; no byte evidence is possible until bytes reach CAPT. Review
   tool-call / image / local endpoint behavior separately; don't flip every
   provider to SSE with one flag.
2. **Spend authority**: adopt approval-bound integer-unit tariffs, token and
   cost ceilings, transactional reserve-before-send, conservative outstanding
   liability and separately authorized later settlement. A session counter
   is neither a hard spend limit nor a persistent ledger reserve. Reuse the
   audited manifest admission work when ready, without importing an
   unqualified experimental implementation. Existing lost calls cannot be
   retroactively reconstructed by this patch.
3. **Selection**: version a testable selection protocol with immutable
   pre-selection candidate census, independently randomized presentation,
   comparison criteria and a separate evaluation stage. Avoid retroactively
   changing what a prior one-call v2 approval permitted.
4. **External integration**: Commander needs narrowly scoped, digest-bound
   staging retrieval (prefer a typed artifact retrieval grant over an
   unrestricted filesystem root) and a connector execution lifetime
   independent of result polling. Arena must verify response and artifact
   hashes, register prompt construction and scoring through CAPT evidence,
   and retain per-round budget plans. Session ceiling changes are operator
   configuration, not code repair. Do not raise them silently.
5. **Qualification**: test on an isolated instance with actual daemon IPC,
   crash, transport and provider/account billing record fixtures; independent
   rerun before production activation. Existing caller paths using a
   standalone ProviderDriver without a durable host observer retain only
   transient per-run accounting. TIA/Commander end-to-end integration is
   not asserted.

## Verification

New tests exercise actual EventStore, synthetic HTTP response pieces,
multiple physical attempts against a shared governor, unknown cost,
generation conflict, service clock and SIGKILL/reopen with already-persisted
prefix observation. Tests do not invoke a model or paid endpoint. The
daemon tests require an AF_UNIX listener, which this execution environment
could not bind (initial paths too long; shortened scratch path also
returned EPERM). That suite must run on a suitable host; do not mark it
passed or modify the sandbox to obtain a green result.
