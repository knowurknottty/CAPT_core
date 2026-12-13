# Intent compiler integration R1: OMNI/META v2 + FORGE/SIGMA admission

Status: integration branch `claude/project-thread-ssbjvd` (PR #269). Draft. Not merged, not deployed,
no live model calls made. Supersedes the stage-contract notes in
`CAPT_PROMPT_ENHANCER_OMNI_META_V2.md` where they differ (stage contract is now version 3).

## Identity

| Item | Value |
|---|---|
| Base | `main` at `2bc3f5c` (unchanged at check time) |
| PR #269 head before this work | `9bef655` (OMNI/META stage contract v2) |
| PR #270 head integrated | `caf2c80` (FORGE/SIGMA deterministic admission + pinned repository snapshot), author `knowurknottty`; merged into this branch at `dd8020e`. #270's own branch is untouched. |
| Mandate | `CAPT_OPUS_Intent_Compiler_Integration_Mandate_R1.md` (operator upload); only the defect register, acceptance cases and receipt format were used. Reviewer SHAs, crew notes and scope sections were treated as context. |

## Architecture after integration

```
operator prompt
  -> router.route_stages            deterministic: clause classification, deliverables,
                                    clarification gate (no model call when underspecified)
  -> OMNI  -> META                  structured results; META appends, never rewrites
  -> FORGE -> SIGMA                 only for software-design routes; deterministic admission
                                    (engineering.py) with conserved contract + pinned snapshot
  -> sdr.build_artifact             SIGMA's typed SDR (capt.sdr/1) validated by code
  -> service lifecycle gate         refused > blocked > draft_generated > ready_for_approval
  -> prompt_proposals approval      upgrade only when ready, artifact valid, no blocking questions
```

The lifecycle status is computed by code from stage records, admission results and validator output. No model
field can make a proposal ready.

## Finding matrix

Every item: source receipt, then the test(s) that pin it. "Partial" means the residual is named below.

| ID | Disposition | What changed (source) | Pinned by |
|---|---|---|---|
| IC-01 | Closed | SIGMA returns a typed SDR (`sdr` wire field). `sdr.py` normalizes, validates (sections, FR/NFR/AC/ASM/Q/DEC ids, two-way traceability, exact operator `sourceSpan`, placeholder detection, conservation) and renders Markdown. Template output is refused. `service._sdr_artifact`. | `test_template_output_is_rejected`, `test_operator_origin_requires_exact_quote`, `test_traceability_is_checked_both_ways`, `test_two_unrelated_requests_produce_different_documents`, `test_valid_sdr_route_is_ready_and_carries_a_populated_artifact` |
| IC-02 | Closed | `router._classify` / `_deliverables` split clauses; a document clause no longer pre-empts an engineering clause. Deliverables are recorded (`software_design`, `document:<kind>`). | `test_software_design_requests_route_to_sdr_with_all_deliverables` (A1, A3, A4, A5, A6, A10), `test_A9_standard_mode_cover_letter_has_no_sdr_route` |
| IC-03 | Closed | Stage records carry `status` (`not_run`/`admitted`/`refused`). Any refusal makes the proposal `refused`. | `test_A11_sigma_refusal_is_refused_not_ready`, `test_B8_refused_forge_blocks_eligibility_even_if_sigma_is_valid` |
| IC-04 | Closed | `prompt_proposals.request_prompt_proposal_approval` raises `PROMPT_PROPOSAL_NOT_ELIGIBLE_FOR_UPGRADE` unless status is `ready_for_approval`, the artifact (if any) is `valid`, and no blocking questions are open. Original/edited selections stay available and are not "enhanced ready". | `test_B14_blocked_proposal_never_reaches_approval_builder` (runs the real relay; asserts no approval) |
| IC-05 | Closed | #270 merged into this branch; conflicts in `models.py`, `service.py`, `prompt_proposals.py` resolved by composition. Schema edited, bindings regenerated; drift check OK. | Full suite and contract drift (see Tests) |
| IC-06 | Closed | Criteria, constraints and inputs only accumulate across all stages (`service.compile`, `EngineeringCompilation.admit`). META additions are appended to the executor prompt (`stages.append_review_additions`), not only to the verification contract. | `test_A13_empty_engineering_arrays_never_erase_prior_criteria`, `test_meta_additions_reach_the_executor_prompt_in_standard_mode`, `test_meta_does_not_rewrite_execution_prompt` |
| IC-07 | Closed | `engineering.OperatorDecisions` judges each clause separately with polarity and literal-value scope. Mentioning a category is not permission; repository/model text never creates a decision. | `test_B1_…`, `test_B2_…`, `test_B3_…`, `test_B4_…` |
| IC-08 | Closed | Admitted inputs are rendered in the execution contract and must appear in the SDR (conservation check). | `test_B7_admitted_input_missing_from_sdr_fails_conservation` |
| IC-09 | Closed | Word count removed. `_underspecified` needs a task signal or product noun plus content, or a stated need. Explicit stage selection cannot skip the gate; explicit FORGE/SIGMA yields `draft_generated` only. | `test_B5_…`, `test_B6_short_actionable_task_is_not_rejected_for_word_count`, `test_explicit_engineering_stage_is_a_preview_never_ready`, `test_A2_ambiguous_deliverable_is_never_routed_to_sdr_or_ready` |
| IC-10 | Closed | `StructuredStageResult.structured_digest()` binds the full structured result + contract version; stored as `stageResultDigest` and in provenance. | `test_B9_same_rendering_different_meta_critique_has_different_digest` |
| IC-11 | Partial | Snapshot now bounded by entries (20,000) and wall time (10 s) as well as bytes/depth, marks `truncated`, never follows symlinks outside the root. Residual: no re-check of the tree at execution time. | `test_B12_entry_bound_truncates_and_outside_symlink_is_not_followed` |
| IC-12 | Closed | No NFC or case folding of model text; identity is whitespace-normalized and case-sensitive. | `test_A12_case_distinct_identifiers_both_survive`, `test_B11_normalization_sensitive_literal_is_preserved_exactly` |
| IC-13 | Closed (inherited) | `strict_json_loads`: duplicate keys rejected, NaN/Infinity rejected, depth ≤ 32. `finish_reason` must be `stop`/absent; `length`, `content_filter`, refusal are classified separately. Timeout/5xx/interrupted stops failover. Inherited: `main` already accepted `content_filter` and last-wins duplicate keys; #269 carried that forward. | `test_B10_strict_envelope_classification`, `test_B19_uncertain_remote_outcome_stops_failover` |
| IC-14 | Closed | `blockingQuestions` (≤ 3 per stage) and SDR blockers (blocked sections, blocking open questions, open/proposed decisions, irreversible assumptions) block. Advisory ambiguities do not. | `test_blocking_question_blocks_but_keeps_partial_artifact`, `test_advisory_ambiguity_alone_does_not_block`, `test_sdr_validator_blockers_gate_proposal_status_end_to_end` |
| IC-15 | Partial | Proposal provenance states that `confidence` encodes execution (1.0/0.0) and is not calibrated; admission never reads it. Residual: the raw model artifact is not stored separately from the normalized display. | Existing provenance tests |

## Defects found during this work

Both were found by running the demonstration script, not by the mandate's register:

1. **SDR blockers did not gate status.** Only lexical decision requests reached the lifecycle gate, so an SDR the
   validator marked `blocked` still produced `ready_for_approval`. Fixed in `service.compile`; the new
   end-to-end test fails 4/4 against the old line (mutation-checked).
2. **META additions were invisible to the executor in standard mode.** They reached the verification contract
   but not the prompt. Fixed with `append_review_additions`.

## Demonstrations

`docs/architecture/CAPT_INTENT_COMPILER_DEMOS.md`, regenerated by `python3 scripts/prompt_compiler_demos.py`.
All stage replies are **scripted fixtures**; they show CAPT's deterministic behaviour, not model quality.

| # | Case | Result |
|---|---|---|
| 1 | A1 Outlook room booking, hosting unknown | `blocked`; populated SDR with Q-1 and blocked integrations section, readable but not approval-eligible |
| 2 | Same, hosting stated | `ready_for_approval`, SDR `valid` |
| 3 | A4 tracker + staff guide | `ready_for_approval`; deliverables `software_design, document:guide`; guide traced to FR-1/FR-3 |
| 4 | A9 cover letter, normal mode | OMNI → META only, no SDR, META addition appended |
| 5 | Template SDR | `refused`, SDR `invalid` |
| 6 | "do it" | `clarification_required`, no stage dispatched |

## Tests (run in this container, 2026-12-10)

- `tests/capt_runtime/test_intent_compiler_mandate.py`: 44 offline cases, all pass.
- Full `pytest tests`: 2897 passed, 96 skipped, 2 failed. Both failures also fail on unmodified `main` here because
  the container has no OpenSSH (`test_runtime_composition_owns_slice_a_registry_and_broker`,
  `test_headless_refresh_refuses_before_mutation`).
- `tests/test_tui_dogfood.py::test_dispatch_transport_failure_preserves_approval_for_retry` failed once under
  full-suite load (`NoMatches '#prompt'` at mount) and passed in every isolated and repeated run, on this branch
  and on `main`. The test runs with enhancement OFF, so it does not reach the compiler. Treated as a pre-existing
  timing race; not modified.
- `python3 contracts/tools/check_drift.py`: OK. TypeScript bindings `npm run build` + `npm run check`: clean.
  `node contracts/tools/ts_parity.mjs`: 35 cases, 0 failures.
- Not run: Swift tests (no toolchain), security scanners, any live model.

## Security and cost

No provider, credential, network call or spend was used. Failover no longer retries on an uncertain remote
outcome, so a timed-out paid call is never silently duplicated on a fallback. Approving a design artifact
grants no tool or provider authority; execution still passes the ordinary runtime policy.

## Five-pass review

1. **Contract:** wire schemas require every key; validator treats new keys as optional for older replies.
2. **Authority:** status derives only from code; approval builder re-checks eligibility server-side.
3. **Conservation:** lists only grow; SDR must carry every conserved item; META appends.
4. **Failure paths:** refused, blocked, unavailable, clarification and preview each tested; malformed provider
   envelopes fail closed.
5. **Evidence honesty:** demos labelled scripted; skipped/unrun checks listed above.

## Residuals and release disposition

| Phase | Disposition | Why |
|---|---|---|
| Deterministic compiler, gate, SDR validator | GO for review | Tested end to end offline |
| Live model quality (B18, M4) | NO-GO | No live stage has run under contract v3 |
| Swift UI | NO-GO | `isApprovalSelectable` unchanged: blocked/refused proposals are not selectable there at all (fails closed, but original/edited cannot be chosen) |
| Execution-time tree check (IC-11) | NO-GO | Not implemented |
| Merge / deploy | Operator decision | Not done |

Backlog (E1–E12 from the mandate) was not implemented.
