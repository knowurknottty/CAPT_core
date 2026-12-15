from __future__ import annotations

import pytest

from capt_runtime.errors import AuthorityViolation
from tests.capt_runtime.sdr_fixture import sdr_for_payload
from capt_runtime.prompt_compiler import (
    BoundedPromptCompilerRunner,
    CompilerProvider,
    PromptCompileRequest,
    PromptCompiler,
    PromptStageName,
    StructuredStageResult,
    route_stages,
)


def _request(**overrides):
    values = {
        "original_prompt": "Write a concise incident report for the failed provider run.",
        "target_root": "/workspace/project",
        "requested_engine": "AUTO",
        "mode": "normal",
        "requested_capabilities": ("cap.fs.read",),
    }
    values.update(overrides)
    return PromptCompileRequest(**values)


def test_auto_routes_substantive_work_through_omni_then_meta():
    route = route_stages(_request())

    assert isinstance(route, tuple)
    assert route.stage_chain == (PromptStageName.OMNI, PromptStageName.META)
    assert "substantive" in route.rationale.lower()


def test_auto_runs_prompt_intelligence_for_list_and_match_research_request():
    seen = []

    def transport(payload):
        seen.append(payload)
        return {
            "stage": payload["stage"],
            "outcome": "subnet-to-project match",
            "scope": "current Bittensor subnets and Inversion Labs projects",
            "inputs": ["operator prompt"],
            "outputs": ["current subnet inventory", "project match matrix"],
            "constraints": ["preserve requested project emphasis"],
            "successCriteria": ["all current subnets are considered"],
            "ambiguities": [],
            "requestedCapabilities": [],
        }

    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("llamacpp", "local-qwen", "local"),
    ).compile(_request(
        original_prompt=(
            "llist all the current bittensor subnets and match any of inversion labs "
            "projects especially within biocapt, capt, capt mcp, capt tia, the capt "
            "hermes plugin etc"
        ),
        requested_capabilities=(),
    ))

    assert proposal.status == "ready_for_approval"
    assert proposal.proposed_prompt != proposal.original_prompt
    assert seen
    assert all(record.execution_enabled for record in proposal.stage_records)


def test_underspecified_request_requires_clarification_without_inventing_intent():
    proposal = PromptCompiler().compile(_request(original_prompt="help"))

    assert proposal.status == "clarification_required"
    assert proposal.proposed_prompt == "help"
    assert proposal.unresolved_questions
    assert proposal.requested_capabilities == ()


def test_software_routing_includes_specialists_but_execution_is_disabled():
    proposal = PromptCompiler().compile(_request(
        original_prompt="Implement a tested fix for the provider run failure.",
        mode="software-development",
    ))

    assert proposal.stage_chain == (
        PromptStageName.OMNI,
        PromptStageName.META,
        PromptStageName.FORGE,
        PromptStageName.SIGMA,
    )
    assert all(
        record.execution_enabled is False
        for record in proposal.stage_records
        if record.stage in (PromptStageName.FORGE, PromptStageName.SIGMA)
    )


def test_off_is_a_no_rewrite_proposal():
    proposal = PromptCompiler().compile(_request(requested_engine="OFF"))

    assert proposal.proposed_prompt == proposal.original_prompt
    assert proposal.proposed_prompt_digest == proposal.original_prompt_digest
    assert proposal.stage_chain == ()


def test_no_permitted_model_fallback_is_a_no_op_and_never_remote_dispatches():
    proposal = PromptCompiler().compile(_request())

    assert proposal.status == "compiler_unavailable"
    assert proposal.proposed_prompt == proposal.original_prompt
    assert proposal.proposed_prompt_digest == proposal.original_prompt_digest


def test_structured_stage_contract_is_closed_and_rejects_invalid_stage_names():
    with pytest.raises(ValueError, match="unknown keys"):
        StructuredStageResult.from_model_output({
            "stage": "OMNI",
            "outcome": "report",
            "scope": "provider failure",
            "inputs": [],
            "outputs": ["report"],
            "constraints": [],
            "successCriteria": ["clear"],
            "ambiguities": [],
            "surprise": True,
        })
    with pytest.raises(ValueError, match="unknown prompt stage"):
        StructuredStageResult.from_model_output({
            "stage": "NOT_A_STAGE",
            "outcome": "report",
            "scope": "provider failure",
            "inputs": [],
            "outputs": ["report"],
            "constraints": [],
            "successCriteria": ["clear"],
            "ambiguities": [],
        })


def test_stage_cannot_add_capabilities_outside_intent_and_mode_policy():
    compiler = PromptCompiler()
    request = _request(requested_capabilities=("cap.fs.read",))
    result = StructuredStageResult.from_model_output({
        "stage": "OMNI",
        "outcome": "report",
        "scope": "provider failure",
        "inputs": [],
        "outputs": ["report"],
        "constraints": [],
        "successCriteria": ["clear"],
        "ambiguities": [],
        "requestedCapabilities": ["cap.fs.write"],
    })

    with pytest.raises(AuthorityViolation, match="capability escalation"):
        compiler.admit_stage_result(request, result)


def test_local_runner_receives_analysis_only_closed_context_and_records_provider():
    seen = []

    def transport(payload):
        seen.append(payload)
        return {
            "stage": payload["stage"], "outcome": "incident report",
            "scope": "provider run", "inputs": ["prompt"],
            "outputs": ["report"], "constraints": ["preserve objective"],
            "successCriteria": ["evidence included"], "ambiguities": [],
            "requestedCapabilities": [],
        }

    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("ollama", "local-model", "local"),
    ).compile(_request())

    assert proposal.status == "ready_for_approval"
    assert proposal.proposed_prompt != proposal.original_prompt
    assert [payload["stage"] for payload in seen] == ["OMNI", "META"]
    assert all(payload["analysisOnly"] is True for payload in seen)
    assert all(payload["allowedCapabilities"] == ["cap.fs.read"] for payload in seen)
    assert all(record.provider_id == "ollama" for record in proposal.stage_records)
    assert proposal.verification_contract.acceptance_criteria == ("evidence included",)


def test_runner_payload_contains_stage_instructions_and_closed_response_contract():
    seen = []

    def transport(payload):
        seen.append(payload)
        return {
            "stage": payload["stage"], "outcome": "incident report",
            "scope": "provider run", "inputs": ["prompt"],
            "outputs": ["report"], "constraints": ["preserve objective"],
            "successCriteria": ["evidence included"], "ambiguities": [],
            "requestedCapabilities": [],
        }

    PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("ollama", "local-model", "local"),
    ).compile(_request())

    assert all(payload["instructions"] for payload in seen)
    assert all(payload["responseSchema"]["additionalProperties"] is False for payload in seen)
    assert all("providerSecret" not in payload for payload in seen)
    assert all("tools" not in payload for payload in seen)


def test_meta_observes_omni_without_rewriting_execution_prompt():
    def transport(payload):
        stage = payload["stage"]
        return {
            "stage": stage,
            "outcome": "omni execution contract" if stage == "OMNI" else "meta telemetry only",
            "scope": "operator request",
            "inputs": ["operator prompt"],
            "outputs": ["execution prompt"],
            "constraints": ["preserve operator intent"],
            "successCriteria": ["reviewable"],
            "ambiguities": [],
            "requestedCapabilities": [],
        }

    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("openrouter", "test-model", "remote"),
        remote_compilation_authorized=True,
    ).compile(_request(requested_engine="AUTO"))

    assert proposal.stage_chain == (PromptStageName.OMNI, PromptStageName.META)
    assert proposal.stage_records[1].input_digest == proposal.stage_records[1].output_digest
    assert proposal.proposed_prompt_digest == proposal.stage_records[0].output_digest


def test_software_keywords_in_general_writing_never_activate_development_engines():
    prompt = (
        "Craft a whitepaper about the CAPT architecture and software development "
        "capability, cohorts, vessels, ledger, and memory."
    )
    normal = route_stages(_request(original_prompt=prompt))
    selected_dev = route_stages(_request(original_prompt=prompt, mode="software-development"))
    assert normal.stage_chain == selected_dev.stage_chain == (
        PromptStageName.OMNI, PromptStageName.META
    )


def test_technical_writing_never_leaks_into_dev_stages():
    prompts = (
        "Write a whitepaper about the CAPT API, code, tests, and governance.",
        "Craft a report about software development and bug fixes.",
        "Create slides explaining the repository and its APIs.",
    )
    for prompt in prompts:
        route = route_stages(_request(original_prompt=prompt, mode="software-development"))
        assert route.stage_chain == (PromptStageName.OMNI, PromptStageName.META)
        for engine in ("FORGE", "SIGMA"):
            with pytest.raises(ValueError, match="FORGE_SIGMA_REQUIRE_DEVELOPMENT_TASK_AND_MODE"):
                route_stages(_request(
                    original_prompt=prompt,
                    mode="software-development",
                    requested_engine=engine,
                ))


def test_software_task_requires_explicit_development_mode_for_specialists():
    prompt = "Implement and test a provider selection fix."
    assert route_stages(_request(original_prompt=prompt)).stage_chain == (
        PromptStageName.OMNI, PromptStageName.META
    )
    assert route_stages(_request(original_prompt=prompt, mode="software-development")).stage_chain == (
        PromptStageName.OMNI, PromptStageName.META,
        PromptStageName.FORGE, PromptStageName.SIGMA,
    )


def test_manual_forge_sigma_cannot_bypass_development_gate():
    with pytest.raises(ValueError, match="FORGE_SIGMA_REQUIRE_DEVELOPMENT_TASK_AND_MODE"):
        route_stages(_request(original_prompt="Write a whitepaper about code.", requested_engine="FORGE"))
    with pytest.raises(ValueError, match="FORGE_SIGMA_REQUIRE_DEVELOPMENT_TASK_AND_MODE"):
        route_stages(_request(original_prompt="Write a whitepaper about code.", requested_engine="SIGMA", mode="software-development"))


def test_auto_routes_software_work_through_all_standard_engines():
    route = route_stages(_request(original_prompt="Implement and test a provider selection fix.", mode="software-development"))
    assert route.stage_chain == (
        PromptStageName.OMNI,
        PromptStageName.META,
        PromptStageName.FORGE,
        PromptStageName.SIGMA,
    )


def test_forge_sigma_execute_with_bounded_repository_context(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "README.md").write_text("provider selection requires tests\n", encoding="utf-8")
    seen = []

    def transport(payload):
        seen.append(payload)
        assert payload["analysisOnly"] is True
        if payload["stage"] in {"FORGE", "SIGMA"}:
            assert payload["stageContext"]["repository"]["fileCount"] == 1
            assert payload["stageContext"]["epistemicClass"] == "advisory"
        out = {
            "stage": payload["stage"],
            "outcome": "provider selection fix",
            "scope": "repository",
            "inputs": ["bounded repository observation"],
            "outputs": ["tested change"],
            "constraints": ["preserve CAPT authority"],
            "successCriteria": ["tests pass"],
            "ambiguities": [],
            "requestedCapabilities": [],
        }
        if payload["stage"] == "SIGMA":
            # Software-design routes must deliver a populated SDR (IC-01).
            out["sdr"] = sdr_for_payload(payload)
        return out

    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("mtplx", "qwen3.8-27b-mtplx", "local"),
    ).compile(_request(
        original_prompt="Implement and test a provider selection fix.",
        mode="software-development",
        target_root=str(root),
    ))

    assert [p["stage"] for p in seen] == ["OMNI", "META", "FORGE", "SIGMA"]
    assert all(record.execution_enabled for record in proposal.stage_records)
    assert proposal.status == "ready_for_approval"
    assert proposal.artifact["kind"] == "software_design_requirements"
    assert proposal.artifact["status"] == "valid"


def test_model_ambiguities_are_advisory_and_do_not_block_approval():
    def transport(payload):
        return {
            "stage": payload["stage"],
            "outcome": "bounded review",
            "scope": "current request",
            "inputs": ["operator prompt"],
            "outputs": ["review"],
            "constraints": ["preserve intent"],
            "successCriteria": ["operator can approve"],
            "ambiguities": ["Optional preference: exact presentation format is unspecified"],
            "requestedCapabilities": [],
        }

    proposal = PromptCompiler(
        runner=BoundedPromptCompilerRunner(transport),
        provider=CompilerProvider("openrouter", "z-ai/glm-5.3-flash", "remote"),
        remote_compilation_authorized=True,
    ).compile(_request(requested_engine="OMNI"))

    assert proposal.status == "ready_for_approval"
    assert proposal.unresolved_questions == (
        "Optional preference: exact presentation format is unspecified",
    )


@pytest.mark.parametrize("field", ["scope", "outcome"])
def test_long_narrative_field_preserved_without_item_ceiling(field):
    from capt_runtime.prompt_compiler.stages import render_execution_prompt
    value = "Detailed engineering requirement. " * 300
    wire = {"stage": "OMNI", "outcome": "Outcome", "scope": "Scope",
            "inputs": [], "outputs": [], "constraints": [], "successCriteria": [],
            "ambiguities": [], "requestedCapabilities": []}
    wire[field] = value
    result = StructuredStageResult.from_model_output(wire)
    assert getattr(result, field) == value.strip()
    assert value.strip() in render_execution_prompt("Original objective", result)


@pytest.mark.parametrize("field", ["scope", "outcome"])
def test_long_narrative_field_retains_control_character_guard(field):
    wire = {"stage": "OMNI", "outcome": "Outcome", "scope": "Scope",
            "inputs": [], "outputs": [], "constraints": [], "successCriteria": [],
            "ambiguities": [], "requestedCapabilities": []}
    wire[field] = "x" * 2127 + chr(0x202e)
    with pytest.raises(ValueError, match="forbidden control or bidi"):
        StructuredStageResult.from_model_output(wire)
