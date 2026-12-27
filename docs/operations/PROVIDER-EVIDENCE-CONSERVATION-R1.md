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

## R2 — narrow approval-bound text stream (candidate, not activated)

R2 addresses item 1 above **for one-request OpenRouter text cohorts only**.
It does not silently change existing approvals or change the default
response transport. The normalized, immutable HumanApproval cohort binding
must explicitly contain:

```json
{
  "cohortId": "example",
  "vesselsPerCohort": 22,
  "configurationId": "review",
  "maxPhysicalProviderRequests": 1,
  "responseTransport": "openrouter_sse_text_v1"
}
```

The field changes the approval digest. Only the tool-free execution path
may select it; exact canonical HTTPS chat-completions endpoint and persistent
encrypted ledger observer/writer are required. It refuses incompatible
tools, images, providers, multiple choices and absent capture facilities,
before the physical request reservation. Old approvals lack the field and
remain JSON. No feature flag or new approval was issued on the live host.

The parser handles fragmented UTF-8, LF/CRLF, comment lines, multiline
data events, terminal finish, the content-free accounting frame (including
OpenRouter's repeated finish), and the DONE sentinel. It refuses malformed
or duplicate JSON fields, conflicting canonical generation IDs, tool and
non-text deltas, unexpected terminal transitions, or provider errors. No
retry or automatic fallback. Successful stream transport requires a valid
finish and DONE; even finish + usage without DONE remains indeterminate on
this deliberately conservative general Core path. A content-filter finish
also fails the call. Missing accounting remains unknown.

Official provider references checked during implementation:
- https://openrouter.ai/docs/api_reference/streaming
- https://openrouter.ai/docs/cookbook/administration/usage-accounting

Visible answer fragments are committed as encrypted rows with an
authenticated per-attempt chain head **while reading**, before proceeding
to the next event. The capture is deliberately *quarantined, unverified*
and is not the normal finished artifact, a chain-ledger completion event,
or an authorization to resend. It has exact UTF-8 byte/digest/fragment
metadata; normal finished artifact text may use existing whitespace
normalization. A premature failure creates no final answer artifact.
The capture does not retain hidden reasoning, arbitrary header contents,
raw SSE frames, provider errors or tool arguments. The exact supplied
bearer credential is fenced even across event boundaries; a matching
incomplete suffix may be withheld on loss. Arbitrary other secrets in
model-visible output cannot be reliably detected, so capture requires the
explicit new approval and encryption. Do not give an untrusted agent the
ledger key.

The per-attempt bound is 2 MiB visible UTF-8, 100,000 fragments/events,
256 KiB per SSE event, and the existing 96 MiB wire ceiling. Reads and writes
remain deadline bounded at the driver boundary; a storage call already
in progress can complete after the deadline until the authoritative loss
transition closes the writer. No proof of remote cancellation or no-bill
is inferred. Provider buffering, incomplete events and uncommitted bytes
remain unrecoverable. Sustained high-rate stream performance, overall
disk quota, retention/purge policy and actual host IPC require further
qualification; the cap is not a whole-ledger storage limit.

Accounting is committed on arrival as a separate `accounting` observation,
and charged once to the process-local governor. A later successful stream
upgrades this to `usage` without charging twice; interrupted streams
preserve the reported amounts without a completion boundary. If no usage
arrives, cost remains unknown. This is not independent billing proof or
a hard budget reservation.

The read-only daemon query
`{"op":"provider_text_capture_status","driverRunId":"dr-...","attempt":1}`
returns verified retained-fragment metadata, not text. For trusted local
recovery, EventStore.get_provider_text_capture(run_id, attempt) verifies
the encrypted fragments against the encrypted head and returns unverified
text along with its digest. A missing fragment/head or bad authenticated
record fails closed. The projection is not an independently anchored
ledger chain: wholesale deletion of both head and parts is not detectable
by this projection alone. Typed operator-authorized text delivery and
governed evidence ingestion remain open; no new remote text read was added.

Verification includes real encrypted scratch EventStore, synthetic SSE
transport, exact byte split including UTF-8/CRLF, standard driver submission,
normal and incomplete stream, deadline after accounting, split credential
echo, approval digest sensitivity, incompatible admissions, deleted-tail
verification, and SIGKILL/reopen both after a visible fragment and after
an accounting observation. No provider inference, keys, live grant,
installation or activation. Actual daemon integration was not requalified
here (R1 host bind restriction remains). Other R1 gaps remain outstanding.
