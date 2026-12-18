# FORGE/SIGMA deterministic admission (2026-12-10)

Status: source present, tested (unit + compiler integration). Not yet integrated
into a release, not installed, no live-provider evidence. See
`source present -> tested -> integrated -> installed -> live dependency proven -> release proven`.

Scope: the FORGE and SIGMA prompt-compilation stages only
(`capt_runtime/prompt_compiler/engineering.py`, `repository_intelligence.py`,
and the FORGE/SIGMA branch of `PromptCompiler.compile`). OMNI and META are
owned by a parallel change and are deliberately untouched, apart from the
shared loop noted below.

## Problems in the previous FORGE/SIGMA path

| # | Problem | Consequence |
|---|---|---|
| P1 | "Never claim completion" was enforced only by model instructions (`stages.py`, provider system prompt) | A stage output such as "fix has been implemented and verified" or `BUILD_READY` was rendered into the execution prompt as "Resolved outcome" and offered for approval |
| P2 | Success criteria of the last stage became `verificationContract.acceptanceCriteria` with no check | Circular criteria ("SIGMA emits READY") and lifecycle tokens could become the run's acceptance criteria |
| P3 | `render_execution_prompt` drops `ambiguities`; SIGMA could also drop FORGE's flags | Ambiguities reached `unresolvedQuestions` only, never the executor; a SIGMA reconciliation could silently discard FORGE constraints |
| P4 | With no upstream criteria, FORGE/SIGMA scanned for a hardcoded expectation ("Implement the operator objective and produce evidence ...") | Lexical "matches" against invented text were offered to the model as repository evidence |
| P5 | FORGE and SIGMA each rescanned the repository | The two stages could observe different trees; the approval bound to nothing about the evidence |
| P6 | Upstream criteria up to 2048 chars were passed to a matcher that rejects > 1024 | `ValueError` aborted the whole compile (reproduced by `test_overlong_upstream_criterion_does_not_crash_compile`) |
| P7 | Each engineering stage re-labelled the previous compiled prompt as "Original objective" | The approved prompt misattributed model-authored text as the operator's objective |

## Change

* `admit_engineering_stage` (pure function, no model): refuses a stage whose
  outcome or scope asserts lifecycle state or completion, or decides an
  operator-reserved category the operator did not raise; removes such list
  items, and circular criteria, individually. Every refusal/removal is a
  finding with a stable code in `unresolvedQuestions`:
  `E-SIGMA-STATE-CLAIM`, `E-SIGMA-COMPLETION-CLAIM`, `E-REQ-CIRCULAR`,
  `E-REQ-RESERVED`, `E-SIGMA-STAGE-REFUSED`, `W-SIGMA-RECONCILIATION-DROP`.
* Refused stage: the execution prompt does not advance (record output digest
  equals input digest).
* `RepositorySnapshot`: one bounded scan per compile, shared by FORGE and
  SIGMA. Its digest commits to root, limits, every admitted file's
  path/size/sha256, exclusions, and truncation. It appears in the rendered
  prompt (so HumanApproval of the prompt digest binds to it), in
  `PromptStageRecord.evidence_digest`, and in the proposal's per-stage
  `provenanceDigest` (FORGE/SIGMA only; OMNI/META digests are unchanged).
* Model-visible stage context drops per-file hashes (committed by the
  digest), labels where expectations came from (`operator_objective` or
  `upstream_stage:<STAGE>`), and says model-authored expectations are not
  evidence.
* Engineering prompt rendering: operator objective verbatim once; upstream
  contract labelled advisory; criteria labelled model-proposed; open
  ambiguities carried from every engineering stage; operator decisions
  section; items SIGMA dropped shown for review; a completion rule.

## Revision 2: Intent Compiler Integration Mandate R1 (FORGE/SIGMA items)

Admission version `forge-sigma-admission/2`. OMNI/META items in the mandate
belong to PR #269 and are not addressed here.

| Mandate item | Status in this PR | Evidence |
|---|---|---|
| IC-03 refused stage carried forward as ready; A11, B8 | Closed for FORGE/SIGMA. New `compilationStatus` value `blocked` (schema + regenerated bindings) | `test_a11_*`, `test_forge_completion_claim_*` |
| IC-04 approval builder reachable from ineligible state; B14, B22 | Closed for `blocked` only: `request_prompt_proposal_approval` refuses `selection=upgrade` before the approval builder, and execution-time binding re-checks. Original/edited stay available. `clarification_required` semantics are unchanged (OMNI/META scope) | `test_b14_*`, `test_b22_*`, `test_execution_time_check_*` |
| IC-06 later stage erases or demotes earlier items; A13 | Closed for FORGE/SIGMA: constraints, criteria, and inputs from earlier stages (including the criteria handed in from OMNI/META) are conserved; omitted ones stay binding and are listed as carried | `test_a13_*`, `test_items_sigma_omits_*` |
| IC-07 category mention treated as permission; B1–B4 | Partly closed: per-clause, all-category checks; operator prohibition is never permission (`E-REQ-RESERVED-CONFLICT`); affirmative terms must match the operator's own affirmative terms; repository text never counts. Still lexical: no typed operator decision records yet | `test_b1_*`..`test_b4_*` |
| IC-08 admitted inputs omitted | Closed: rendered and conserved | `test_b7_*` |
| IC-11 snapshot bounds and refusal identity; B12 | Partly closed: entry and wall-clock bounds, excluded-list cap, recorded truncation reasons, digest on refused stages. Not done: execution-time tree re-check | `test_b12_*` |
| IC-12 case folding; A12 | Closed in the engineering layer (exact comparison). PR #269's `_model_strings` case-folds and NFC-normalizes all stage items, which would re-break A12 after merge | `test_a12_*` |
| IC-14 advisory vs blocker | Partly closed: refusal and open reserved decisions are deterministic blockers. Model-reported ambiguities stay advisory (no deterministic basis to block on them) | `test_open_reserved_decision_*` |
| B17 quoted lifecycle literal | Closed: a state token the operator wrote verbatim is a literal | `test_b17_*` |
| IC-01 actual SDR artifact | Not done. Needs a SIGMA-specific output schema, a persisted artifact type, and UI; scoped as the next increment | — |
| IC-05 integrate #269 and #270 | Not done here | — |

UI note: the TUI explains `blocked`. The Swift surfaces treat unknown status as
not selectable (fail closed), so a blocked proposal can only be approved there
by recompiling or turning enhancement off; a Swift change to offer
original/edited for `blocked` is not in this PR (no Swift toolchain here).

## Known limits

* Lexicons are English regular expressions. The seeded-fault corpus in
  `tests/capt_runtime/test_prompt_compiler_engineering.py` is a regression
  floor written by the same author as the patterns, not a recall estimate.
  Paraphrased claims ("the work is wrapped up") pass.
* Reserved-category matching is keyword-based. False positives move an item
  to the decision section (visible), they do not delete it. Prohibitions
  ("never expose ...") stay constraints.
* `compilationStatus` stays `ready_for_approval` when findings exist. This
  keeps the existing decision that model output is advisory and never an
  approval veto. The findings are in front of the human who approves.

## Interface points with OMNI/META

1. FORGE's expectations are the previous stage's `successCriteria`. Today
   that is META's, because the shared loop sets `acceptance_criteria` after
   every stage, including META. If META stops emitting or overwriting
   criteria, FORGE's `expectationSource` becomes `upstream_stage:OMNI` with
   no other change needed.
2. The OMNI-rendered prompt is embedded verbatim as the "Upstream compiled
   contract". Changes to `render_execution_prompt` flow through unchanged.
3. `PromptCompiler.compile` loop is shared. This change wraps it and adds an
   early `continue` for FORGE/SIGMA; OMNI/META lines are unchanged but a
   textual merge conflict in the loop is likely.
4. `prompt_proposals._stage_record` still writes `confidence: 1.0` for every
   executed stage and copies proposal-wide questions/criteria into every
   stage record. That affects FORGE/SIGMA records too and is left to the
   owner of that function.
5. `PromptStageRecord.evidence_digest` is a new optional field (default "").
