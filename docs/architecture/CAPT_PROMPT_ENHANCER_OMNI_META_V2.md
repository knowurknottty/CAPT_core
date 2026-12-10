# Prompt enhancer: OMNI/META stage contract v2

> Superseded in part by `CAPT_INTENT_COMPILER_INTEGRATION_R1.md` (stage contract v3, FORGE/SIGMA
> integration, SDR artifact, blocking tier). This file is kept as the v2 record.

Status: source present and unit-tested. This change did not run a live model
stage. Model behavior under the revised OMNI/META instructions has not been
observed against any provider.

## Scope

OMNI and META are the prompt-enhancer stages of Prompt Intelligence
(`capt_runtime/prompt_compiler`). FORGE/SIGMA compiler stages are unchanged,
apart from the shared renderer label fix described below.

## Defects fixed (each reproduced on the pre-change source, each pinned by a test)

| # | Defect | Effect | Test (`tests/capt_runtime/test_prompt_enhancer_omni_meta.py`) |
|---|--------|--------|------|
| 1 | Router task signals matched substrings (`latest`→test, `prefix`→fix, `planet`→plan, `shower`→show) | Vague prompts skipped clarification and ran billable stages | `test_task_signals_match_whole_tokens_not_substrings` |
| 2 | META `successCriteria` replaced OMNI's contract | Empty META list erased the verification contract while the execution prompt still stated OMNI's criteria | `test_meta_never_erases_omni_acceptance_criteria` |
| 3 | OMNI ambiguities were dropped from the rendered prompt | The executor silently decided what the compiler flagged as open | `test_execution_prompt_carries_open_questions_and_assumptions` |
| 4 | Newlines in model list items were rendered verbatim | Model output could forge a second `Success criteria:` section | `test_model_newlines_cannot_forge_prompt_sections` |
| 5 | Control and bidi-override characters were accepted from model output | Hidden text in an approved prompt (Trojan Source class, CVE-2021-42574) | `test_hidden_control_and_bidi_characters_are_rejected` |
| 6 | Durable stage records copied proposal-wide questions and final criteria into every stage, including stages that never ran; assumptions and constraints were always `[]` | The ledger could not show which stage introduced what | `test_stage_records_carry_their_own_stage_output`, `test_disabled_stages_are_not_credited_with_proposal_content` |
| 7 | Explicit `META` ran alone | META critiqued a compilation that never happened | `test_explicit_meta_runs_omni_first` |
| 8 | `"message": null` in a provider envelope raised `AttributeError` | Escaped failover handling and aborted the proposal command instead of degrading to `compiler_unavailable` | `test_failover_degrades_null_message_to_compiler_unavailable` |
| 9 | UI preview `inspect_prompt` had its own keyword router | Preview said FORGE where the runtime runs OMNI/META | `tests/test_prompt_intelligence.py` |
| 10 | Clarification was detected by substring-matching the route rationale | Rewording a rationale would silently change gating | `test_clarification_is_an_explicit_route_flag_not_rationale_wording` |
| 11 | Duplicate questions across OMNI and META | Inflated question counts in the UI | `test_unresolved_questions_are_deduplicated_across_stages` |

## Contract changes

- The wire schema adds `assumptions` (required on the wire, because strict
  structured output requires every property). The local validator accepts v1
  output without `assumptions` or `requestedCapabilities`.
- `PromptStageRecord.version` is `STAGE_CONTRACT_VERSION = "2"`.
- META receives `stageContext.omniResult` (OMNI's structured output).
- META criteria are additive. They are recorded on the META stage record and
  added to the verification contract. They are not rendered into the execution
  prompt, because META never rewrites it.
- `confidence` in durable stage records still encodes execution (1.0 or 0.0)
  because the contract requires a number. A limitation string now says it is
  not a calibrated model confidence.
- No JSON contract schema changed. Records still validate as `PromptStageRecord`.

## Deliberately not changed (needs an operator decision)

Model-reported ambiguities stay advisory. They do not move status to
`clarification_required`. The service comment and both UIs (TUI and Swift
`isApprovalSelectable`) encode that choice. v2 makes these ambiguities
visible to the executor and the ledger, but it does not let them block a
proposal. A blocking field (for example `blockingQuestions` leading to
`clarification_required`) would need matching UI label changes.
