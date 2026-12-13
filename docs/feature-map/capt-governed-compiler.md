<!-- Generated from docs/feature-map/capt-governed-compiler.featuremap.json mapVersion 1.4.0 by capt_runtime.prompt_compiler.feature_map_doc render. Do not edit. -->
# Feature map: CAPT governed prompt compiler (OMNI, META, FORGE, SIGMA)

`capt.featuremap/1` · ontology `capt.evidence/1` · advisory, not authoritative

Map version 1.4.0 · owner Knowurknot (CAPT maintainer)

Scope: Narrow vertical slice: capt.passes/1 governed compile, no-pivot policy, canonical root, SDR digest binding, feature-map evidence.

Evidence: inferred 33, observed 66

## OMNI

| ID | kind | evidence | statement | detail |
|---|---|---|---|---|
| GOAL-GOVERNED-SDR | goal | observed | An ordinary operator's raw engineering request becomes an implementation-ready SDR through governed, auditable passes, and the executor receives exactly the SDR the human approved. |  |
| GOAL-NO-PIVOT | goal | observed | A normal proposal never turns into an engineering run. |  |
| GOAL-EVIDENCE | goal | observed | Every claim about the feature says whether it is observed, inferred or verified, and nothing is called verified without a passing receipt. |  |
| ACT-OPERATOR | actor | observed | Human operator: writes the request, answers questions about intent, explicitly enables software development, approves. |  |
| ACT-RUNTIME | actor | observed | CAPT RuntimeService: the only authority for state, eligibility, readiness and approval binding. |  |
| ACT-STAGES | actor | observed | OMNI, META, FORGE and SIGMA model stages: advisory producers of drafts, critiques and repairs; never authoritative. |  |
| JRN-SOFTWARE | journey | observed | Software-development proposal: compile, three intent passes with operator answers, explicit toggle, three FORGE and three SIGMA passes, SDR, approval bound to the SDR digest, executor handoff checked against it. | links: GOAL-GOVERNED-SDR, ACT-OPERATOR, ACT-RUNTIME |
| JRN-NORMAL | journey | observed | Normal proposal: three intent passes only; the engineering transition is not offered and is refused by the runtime. | links: GOAL-NO-PIVOT |
| JRN-RESTART | journey | observed | Restart or reconnect: pending questions are restored by id from the stored stream and the same pass resumes without re-asking or double counting. | links: GOAL-GOVERNED-SDR |
| JRN-ALIAS-ROOT | journey | observed | An operator picks a target folder through an alias or symlink path in software-development mode. | links: JRN-SOFTWARE |

## META

| ID | kind | evidence | statement | detail |
|---|---|---|---|---|
| COV-JRN-SOFTWARE | coverage | inferred | Journey JRN-SOFTWARE is exercised by VER-ACCEPTANCE. | links: JRN-SOFTWARE, VER-ACCEPTANCE |
| COV-JRN-NORMAL | coverage | inferred | Journey JRN-NORMAL is exercised by VER-NO-PIVOT-RUNTIME and VER-HARNESS-DAEMON. | links: JRN-NORMAL, VER-NO-PIVOT-RUNTIME, VER-HARNESS-DAEMON |
| COV-JRN-RESTART | coverage | inferred | Journey JRN-RESTART is exercised by VER-CLIENT-RECONNECT. | links: JRN-RESTART, VER-CLIENT-RECONNECT |
| COV-JRN-ALIAS-ROOT | coverage | inferred | Journey JRN-ALIAS-ROOT is exercised by VER-ALIAS-COMPILE. | links: JRN-ALIAS-ROOT, VER-ALIAS-COMPILE |
| GAP-REAL-MODEL | gap | observed | No output-quality evidence from an approved real model route; every SDR so far is scripted and unqualified. |  |
| GAP-NATIVE-UI | gap | observed | The SwiftUI app target (CAPTNativeMac) is not compiled or driven in the Linux container. It builds on macOS and its client logic is exercised by the Swift-client probe against a real daemon and an independent recorder. A native approved-execution witness (approve in the app, then swift_pass_probe --witness on the --serve recorder) is provided as a procedure but has not been performed; Dot's first-hand qualification is outstanding. |  |
| GAP-NEWCHAT-TARGET-ROOT | gap | observed | Native first send used to take the default target root (~/CAPT_core) and drop a root typed beforehand. Patch 0010 binds the visible selection and labels the default; the SwiftUI path itself is verified only on macOS. |  |
| GAP-SNAPSHOT-TRUNCATION | gap | inferred | PR #270 snapshot truncation reasons and clock were not ported; a truncated snapshot is flagged but not explained. |  |
| CON-ALIAS-ROOT | contradiction | observed | The native app accepted an alias target root and ran three intent passes, but FORGE requires a canonical root and refused late as an internal failure. Resolved by refusing the same path before any compiler call with PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL; root enforcement unchanged. | status: resolved; links: JRN-ALIAS-ROOT |
| UNK-MODEL-ROUTE | operator_unknown | inferred | Which approved real model route qualifies the SDR output? | questionId: CAPT-OPQ-MODEL-ROUTE; owner: Capt |
| UNK-EVAL-TARGET | operator_unknown | inferred | Which evaluation target and frozen SDR the comparative experiment uses. | questionId: CAPT-OPQ-EVAL-TARGET; owner: Capt |
| GAP-QUOTE-SUPPORT | gap | observed | Measured false acceptance (P1-4 B-oov): a requirement attributed to the operator with an exact quote that does not support it is admitted when the capability it adds is outside the closed operator-scope vocabulary. Dogfood R2 closed the observed cloud-sync case (B-neg now blocked); structural and lexical checks still do not judge entailment. |  |
| GAP-REPAIR-TARGET-HEURISTIC | gap | observed | Measured false rejection (P1-4 A-alt): when the critic names a different field than the one a legitimate repair changed, the proposal is blocked (fail closed) unless the operator answered the finding. |  |
| GAP-OLD-READER | gap | observed | Tree b7f0ac4e and earlier ignore targetIdentity: in rehearsal it approved and ran a proposal after its target directory was replaced. It cannot be retrofitted; only the pre-rollback gate refuses it. |  |

## FORGE

| ID | kind | evidence | statement | detail |
|---|---|---|---|---|
| SURF-RUNTIME-COMMANDS | surface | observed | RuntimeService commands compile_prompt_proposal, answer_prompt_proposal_questions, resume_prompt_proposal_compilation, enable_prompt_proposal_software_development, request_prompt_proposal_approval. | path: capt_runtime/prompt_proposals.py |
| SURF-FEATURE-MAP-QUERY | surface | observed | Read-only query prompt_proposal_feature_map: projection of a stored proposal; no event, no model call. | path: desktop/capt_runtime_service.py |
| SURF-TUI | surface | observed | Textual TUI pass card: question ids, answer entry, toggle shown only for software proposals. | path: capt_ui/surfaces/tui/app.py |
| SURF-MAC | surface | observed | Native macOS pass card and store: question ids, answers, toggle state, runtime refusal text. | path: capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTPassControls.swift |
| TRG-COMPILE | trigger | observed | Operator submits a request (normal or software-development mode). |  |
| TRG-ANSWER | trigger | observed | Operator answers open UQ-<pass>-<n> questions at the current revision. |  |
| TRG-TOGGLE | trigger | observed | Operator explicitly enables software development. |  |
| PRE-TOGGLE-ELIGIBLE | precondition | observed | Toggle is accepted only for a software-development proposal after intent pass 3 with no open material question. |  |
| PRE-CANONICAL-ROOT | precondition | observed | A software-development target root must be absolute and canonical: no symlink, alias or traversal. |  |
| PRE-HUMAN-ACTOR | precondition | observed | Answers, toggle and approval come from a human operator identity. |  |
| FAIL-ALIAS-ROOT | failure | observed | Alias or symlink target root in software-development mode. | recovery: Refused before any compiler call with PROMPT_PROPOSAL_TARGET_ROOT_NOT_CANONICAL and the canonical path; operator resubmits with that path. No state is written. |
| FAIL-EARLY-TOGGLE | failure | observed | Toggle before pass 3, with an open question, or on a normal proposal. | recovery: Typed refusal; state unchanged; zero engineering calls. |
| FAIL-DIGEST-SUBSTITUTION | failure | observed | Executor handoff names a different or missing SDR digest than the approval. | recovery: none: execution fails closed; a new approval is required. |
| FAIL-CRASH-MID-ENGINEERING | failure | observed | Runtime crashes while an engineering pass is dispatched. | recovery: Resume only with explicit acknowledgement; the interrupted dispatch is never silently re-sent. |
| VER-ACCEPTANCE | verification | inferred | Full acceptance flow with restart, answers, toggle, SDR and bound handoff. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_acceptance_flow_raw_request_restart_answers_toggle_sdr_and_bound_handoff |
| VER-DIGEST | verification | inferred | Executor digest substitution and omission fail closed. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_executor_sdr_digest_substitution_and_omission_fail_closed |
| VER-FAKE-REPAIR | verification | inferred | A no-op repair is refused and not counted as a pass. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_fake_repair_is_refused_not_counted |
| VER-NO-PIVOT-RUNTIME | verification | inferred | Normal proposal toggle refused at the runtime with zero engineering calls. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_normal_proposal_cannot_pivot_to_engineering_and_makes_zero_engineering_calls |
| VER-SOFTWARE-EARLY-THEN-OK | verification | inferred | Software proposal: early toggle refused, then deliberate success after pass 3. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_software_proposal_early_refusal_then_deliberate_success_after_pass_3 |
| VER-CRASH-RESUME | verification | inferred | Crash during engineering resumes only with acknowledgement. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_final_passes.py::test_crash_during_engineering_is_resumable_only_with_acknowledgement |
| VER-CLIENT-RECONNECT | verification | inferred | Client: wrong id, stale revision, early toggle, reconnect restore. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/test_pass_operator_controls.py::test_client_wrong_id_stale_revision_early_toggle_and_reconnect_restore |
| VER-TUI-NO-PIVOT | verification | inferred | TUI offers no engineering transition for a normal proposal. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/test_pass_operator_controls.py::test_tui_normal_proposal_offers_no_engineering_transition |
| VER-ALIAS-COMPILE | verification | inferred | Alias root is refused before any compiler call. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_feature_map_evidence.py::test_alias_root_compile_refused_before_any_compiler_call |
| VER-ALIAS-TOGGLE | verification | inferred | Alias root on toggle is refused and state is unchanged. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_feature_map_evidence.py::test_alias_root_toggle_refused_and_state_unchanged |
| VER-MAP-QUERY | verification | inferred | Feature map query over a real daemon is read-only and non-authoritative. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_feature_map_evidence.py::test_feature_map_query_over_real_daemon_is_read_only |
| VER-ONTOLOGY | verification | inferred | The ontology rejects false claims (verified without receipt, plan as pass, unsourced observed). | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_feature_map_evidence.py::test_ontology_rejects_each_false_claim |
| VER-HARNESS-DAEMON | verification | inferred | Real daemon, plain-shell buffering, ephemeral key: Normal clarification flow (3 passes, zero FORGE/SIGMA), software flow (3+3 passes, SDR digest bound to approval and executor), restarts, refusals, alias root. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_harness_end_to_end.py::test_daemon_acceptance_normal_then_software_with_restarts |
| VER-HARNESS-STAGES | verification | inferred | Each stage alone, then OMNI->META and FORGE->SIGMA jointly, with exact pass counts and an orphan-AC refusal. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_quad_harness_end_to_end.py::test_each_stage_alone_and_paired_handoffs |
| VER-SERVE-LAUNCHERS | verification | inferred | The --serve scratch runtime writes the runtime-venv/bin operator launchers the native app resolves, pinned to the scratch HOME and key; capt-ui reaches the daemon through them. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_swift_pass_probe_serve.py |
| VER-TARGET-BINDING | verification | inferred | Every mode binds the canonical target before compiling; unavailable/non-canonical roots refused with zero compiler calls; retarget or removal refused at approval and execution; legacy identity-missing refused. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_target_binding.py |
| VER-EXEC-WITNESS | verification | inferred | Real daemon + independent recorder: positive reaches the executor exactly once; changed target, revision, prompt and SDR record zero; normal intent-only control; refresh/reconnect read-only; verifier detects tampering. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_exec_witness.py |
| VER-SEMANTIC-MATRIX | verification | inferred | Predeclared semantic-conservation cases with paired controls; false acceptances and false rejections recorded separately. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_semantic_conservation.py |
| VER-DOGFOOD-R2 | verification | inferred | Unsupported scope blocked or refused, prohibitions win over permissions; unbound permanent deletion never reaches Ready (compile, SDR and operator edits); operator edits and answers survive restart and resume; delegated reversible defaults recorded, consequential ones still asked; toggle only after intent pass 3; Normal path usable with zero FORGE/SIGMA calls. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_dogfood_r2.py tests/capt_runtime/test_quad_0015.py tests/capt_runtime/test_quad_0016.py |
| VER-ROLLBACK | verification | inferred | Reader refuses a ledger with an unsupported feature before READY and writes nothing; pre-rollback gate refuses older trees; execution, authority and provenance preserved. | state: runnable; command: python3 -m pytest -q -p no:cacheprovider tests/capt_runtime/test_rollback_safety.py |

## SIGMA

| ID | kind | evidence | statement | detail |
|---|---|---|---|---|
| TRC-THREE-PASSES | trace | observed | Requirement traced to goals, journeys and checks. | subject: Each governed block runs exactly three critique, repair and validate passes; a no-defect pass makes no repair call.; links: GOAL-GOVERNED-SDR, JRN-SOFTWARE, OBL-THREE-PASSES |
| OBL-THREE-PASSES | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: Each governed block runs exactly three passes.; state: unmet; satisfiedBy: VER-ACCEPTANCE, VER-FAKE-REPAIR, VER-HARNESS-STAGES |
| TRC-NO-PIVOT | trace | observed | Requirement traced to goals, journeys and checks. | subject: A normal proposal is refused the engineering transition at RuntimeService and is not offered it in TUI or Mac.; links: GOAL-NO-PIVOT, JRN-NORMAL, OBL-NO-PIVOT |
| OBL-NO-PIVOT | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: Normal proposals never pivot.; state: unmet; satisfiedBy: VER-NO-PIVOT-RUNTIME, VER-TUI-NO-PIVOT, VER-SOFTWARE-EARLY-THEN-OK, VER-HARNESS-DAEMON |
| TRC-DIGEST-BINDING | trace | observed | Requirement traced to goals, journeys and checks. | subject: The canonical SDR digest is bound to approval and to the executor handoff; mismatch or omission fails closed.; links: GOAL-GOVERNED-SDR, OBL-DIGEST-BINDING |
| OBL-DIGEST-BINDING | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: SDR digest bound to approval and execution.; state: unmet; satisfiedBy: VER-DIGEST, VER-ACCEPTANCE, VER-HARNESS-DAEMON |
| TRC-RESUME | trace | observed | Requirement traced to goals, journeys and checks. | subject: Pending questions and interrupted passes resume after restart without guessing, re-asking or double counting.; links: JRN-RESTART, OBL-RESUME |
| OBL-RESUME | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: Resume after restart.; state: unmet; satisfiedBy: VER-CLIENT-RECONNECT, VER-CRASH-RESUME, VER-HARNESS-DAEMON |
| TRC-CANONICAL-ROOT | trace | observed | Requirement traced to goals, journeys and checks. | subject: A software-development proposal with a non-canonical target root is refused before any compiler call, with a typed code.; links: JRN-ALIAS-ROOT, CON-ALIAS-ROOT, OBL-CANONICAL-ROOT |
| OBL-CANONICAL-ROOT | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: Early typed alias-root refusal.; state: unmet; satisfiedBy: VER-ALIAS-COMPILE, VER-ALIAS-TOGGLE |
| TRC-EVIDENCE | trace | observed | Requirement traced to goals, journeys and checks. | subject: Feature maps are non-authoritative and nothing is verified without a passing receipt.; links: GOAL-EVIDENCE, OBL-EVIDENCE |
| OBL-EVIDENCE | obligation | inferred | Evidence required: a passing receipt for every listed verification. | subject: Evidence ontology enforced.; state: unmet; satisfiedBy: VER-ONTOLOGY, VER-MAP-QUERY |

## Sources

| ID | origin | evidence | detail |
|---|---|---|---|
| SRC-ASSIGN-QUAD | document | observed | Operator message 2026-12-11T07:53Z in the SIGMA 3.0 project thread |
| SRC-CAPTAIN-NO-PIVOT | document | observed | Operator message 2026-12-11T17:43Z in the SIGMA 3.0 project thread |
| SRC-ASSIGN-FMAP | document | observed | Operator messages 2026-12-11T09:15Z and 20:37Z in the SIGMA 3.0 project thread |
| SRC-WALKTHROUGH-MAC | document | observed | quad-final-20261211/release-validation README, native walkthrough section |
| SRC-NATIVE-NEWCHAT | repository_file | observed | capt_ui/surfaces/desktop_swift/Sources/CAPTNativeMac/Stores/CAPTOperatorStore.swift `defaultNewChatTargetRoot` sha256 a374cbb82b50 |
| SRC-PROBE-SERVE | repository_file | observed | tests/capt_runtime/swift_pass_probe.py `write_operator_shims` sha256 43c4ebcbb142 |
| SRC-PASSES | repository_file | observed | capt_runtime/prompt_compiler/passes.py `PASSES_PER_PHASE` sha256 fa8573b28a72 |
| SRC-PASSES-TOGGLE | repository_file | observed | capt_runtime/prompt_compiler/passes.py `enable_software` sha256 fa8573b28a72 |
| SRC-PROPOSALS | repository_file | observed | capt_runtime/prompt_proposals.py `enable_prompt_proposal_software_development` sha256 97feece06783 |
| SRC-PROPOSALS-ROOT | repository_file | observed | capt_runtime/prompt_proposals.py `require_canonical_target_root` sha256 97feece06783 |
| SRC-PROPOSALS-BIND | repository_file | observed | capt_runtime/prompt_proposals.py `authoritative_proposal_binding_for_execution` sha256 97feece06783 |
| SRC-PROPOSALS-HUMAN | repository_file | observed | capt_runtime/prompt_proposals.py `_require_human` sha256 97feece06783 |
| SRC-REPO-ROOT | repository_file | observed | capt_runtime/prompt_compiler/repository_intelligence.py `_validate_root` sha256 e4906840d607 |
| SRC-SERVICE | repository_file | observed | desktop/capt_runtime_service.py `prompt_proposal_feature_map` sha256 3bb354d9209e |
| SRC-TUI-CONTROLS | repository_file | observed | capt_ui/operator/pass_controls.py `toggle_availability` sha256 c4a6426b3541 |
| SRC-TUI-APP | repository_file | observed | capt_ui/surfaces/tui/app.py `action_enable_software` sha256 cec739d5d131 |
| SRC-SWIFT-CONTROLS | repository_file | observed | capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTPassControls.swift `CAPTSoftwareToggleState` sha256 edcdc6ee4e1d |
| SRC-SWIFT-CLIENT | repository_file | observed | capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTRuntimeClient.swift `runtimeRejected` sha256 11f5968c1d4b |
| SRC-ONTOLOGY | repository_file | observed | capt_runtime/prompt_compiler/evidence_ontology.py `validate_feature_map` sha256 0b6eb3638794 |
| SRC-PROJECTION | repository_file | observed | capt_runtime/prompt_compiler/feature_map.py `build_proposal_feature_map` sha256 8c3c4d4c6be3 |
| SRC-TARGET-BIND | repository_file | observed | capt_runtime/prompt_proposals.py `bind_target_identity` sha256 97feece06783 |
| SRC-NATIVE-FIRST-SEND | repository_file | observed | capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTOperatorCLI.swift `CAPTFirstSendSelectionResolver` sha256 fb359d498f95 |
| SRC-NATIVE-READINESS | repository_file | observed | capt_ui/surfaces/desktop_swift/Sources/CAPTCoreDesktop/CAPTProposalReadiness.swift `CAPTProposalReadinessResolver` sha256 a45345744330 |
| SRC-EXEC-RECORDER | repository_file | observed | tests/capt_runtime/exec_recorder.py `main` sha256 fcebddd2593a |
| SRC-WITNESS-VERIFY | repository_file | observed | tests/capt_runtime/exec_witness_verify.py `verify` sha256 46be62843150 |
| SRC-LEDGER-READERS | repository_file | observed | capt_runtime/ledger_readers.py `enforce_and_record` sha256 3c3fb279c1c8 |
| SRC-REPAIR-TARGET | repository_file | observed | capt_runtime/prompt_compiler/passes.py `_target_changed` sha256 fa8573b28a72 |
| SRC-SDR-MANDATORY | repository_file | observed | capt_runtime/prompt_compiler/sdr.py `validate_sdr` sha256 ccb41b18fde2 |
| SRC-OPERATOR-SCOPE | repository_file | observed | capt_runtime/prompt_compiler/operator_scope.py `OperatorScope` sha256 5fdc4e80d723 |

Nothing here is verified: an obligation becomes met only from a passing execution receipt.
