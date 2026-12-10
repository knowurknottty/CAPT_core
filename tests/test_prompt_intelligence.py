from capt_ui.operator.prompt_intelligence import CONTEXT_BUDGETS, PromptPreferences, inspect_prompt


def test_auto_preview_matches_runtime_router_for_implementation_prompt():
    from capt_runtime.prompt_compiler import PromptCompileRequest, route_stages

    prompt = "Implement a tested fix for the provider run failure."
    for mode in ("normal", "software-development"):
        proposal = inspect_prompt(prompt, mode=mode)
        runtime = route_stages(PromptCompileRequest(original_prompt=prompt, mode=mode))
        assert proposal.stage_chain == tuple(stage.value for stage in runtime)
        assert not proposal.questions
    dev = inspect_prompt(prompt, mode="software-development")
    assert dev.stage_chain == ("OMNI", "META", "FORGE", "SIGMA")
    assert dev.engine == "SIGMA" and "Reconcile constraints" in dev.optimized_prompt
    # Outside Development Mode the runtime never runs FORGE; the preview
    # used to claim it would.
    assert "FORGE" not in inspect_prompt(prompt).stage_chain


def test_preview_does_not_match_task_signals_inside_other_words():
    proposal = inspect_prompt("the latest planet decoding shower")
    assert proposal.questions


def test_underspecified_prompt_requires_clarification_without_inventing_intent():
    proposal = inspect_prompt("help", "AUTO")
    assert proposal.engine == "OMNI"
    assert proposal.optimized_prompt == "help"
    assert proposal.questions


def test_explicit_off_preserves_prompt():
    proposal = inspect_prompt("Write a report", "OFF")
    assert proposal.engine == "OFF"
    assert proposal.optimized_prompt == "Write a report"


def test_preferences_reject_invalid_persisted_values(tmp_path):
    (tmp_path / "prompt-preferences.json").write_text('{"responseMode":"NO","contextBudget":0,"humanVerificationRequired":false}')
    prefs = PromptPreferences(tmp_path)
    assert prefs.response_mode == "SPOCK"
    assert prefs.context_budget == CONTEXT_BUDGETS[0]
    assert prefs.human_verification_required is False

def test_prompt_preferences_preserve_model_context_capacity_above_presets(tmp_path):
    from capt_ui.operator.prompt_intelligence import PromptPreferences
    prefs = PromptPreferences(tmp_path)
    prefs.set(response_mode="SPOCK", context_budget=1_048_576, human_verification_required=True)
    assert PromptPreferences(tmp_path).context_budget == 1_048_576
    prefs.set(response_mode="SPOCK", context_budget=48_000, human_verification_required=True)
    assert PromptPreferences(tmp_path).context_budget == 48_000
