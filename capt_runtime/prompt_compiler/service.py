"""Runtime-owned orchestration for prompt compilation."""
from __future__ import annotations

import json
from dataclasses import replace
from typing import Any, Iterable, Mapping, Optional, Tuple

from ..contracts import digest
from ..errors import AuthorityViolation
from .models import (
    CompilerProvider,
    PromptCompileProposal,
    PromptCompileRequest,
    PromptStageName,
    PromptStageRecord,
    PromptVerificationContract,
)
from .provider_runner import BoundedPromptCompilerRunner
from .router import PromptRoute, route_stages
from .models import (
    STATUS_BLOCKED,
    STATUS_CLARIFICATION,
    STATUS_DRAFT,
    STATUS_READY,
    STATUS_REFUSED,
    STATUS_UNAVAILABLE,
    _dedupe,
)
from .stages import STAGE_CONTRACT_VERSION, StructuredStageResult, append_review_additions, render_execution_prompt
from .engineering import ENGINEERING_STAGES, EngineeringCompilation, admit_sdr_text
from .sdr import build_artifact, normalize_sdr, sdr_strings
from .passes import (
    PROTOCOL,
    STATUS_AWAITING_TOGGLE,
    PassEngine,
    dissent_lines,
    new_session,
    open_questions,
    operator_corpus,
    render_intent_prompt,
    sdr_handoff_block,
    verification_criteria_from_sdr,
)


class PromptCompiler:
    def __init__(
        self,
        *,
        runner: Optional[BoundedPromptCompilerRunner] = None,
        provider: Optional[CompilerProvider] = None,
        remote_compilation_authorized: bool = False,
    ) -> None:
        self._runner = runner
        self._provider = provider
        self._remote_compilation_authorized = bool(remote_compilation_authorized)

    def admit_stage_result(
        self,
        request: PromptCompileRequest,
        result: StructuredStageResult,
    ) -> StructuredStageResult:
        allowed = set(request.requested_capabilities)
        requested = set(result.requested_capabilities)
        if not requested.issubset(allowed):
            raise AuthorityViolation("prompt stage capability escalation refused")
        return result

    def compile(self, request: PromptCompileRequest) -> PromptCompileProposal:
        if request.pass_action:
            return self._compile_governed(request)
        route = route_stages(request)
        if not route:
            return self._proposal(
                request,
                route,
                status=STATUS_READY,
                proposed_prompt=request.original_prompt,
                stage_records=(),
                requested_capabilities=request.requested_capabilities,
            )

        if self._requires_clarification(route):
            return self._proposal(
                request,
                route,
                status=STATUS_CLARIFICATION,
                proposed_prompt=request.original_prompt,
                stage_records=self._disabled_records(request, route),
                requested_capabilities=(),
                unresolved_questions=("Clarify the intended outcome and scope before execution.",),
            )
        if self._runner is None or self._provider is None:
            return self._proposal(
                request,
                route,
                status=STATUS_UNAVAILABLE,
                proposed_prompt=request.original_prompt,
                stage_records=self._disabled_records(request, route),
                requested_capabilities=request.requested_capabilities,
            )

        if (
            self._provider.endpoint_class == "remote"
            and not request.remote_compilation_authorized
            and not self._remote_compilation_authorized
        ):
            raise AuthorityViolation("REMOTE_COMPILATION_NOT_AUTHORIZED")

        current_prompt = request.original_prompt
        records = []
        unresolved: list[str] = []
        blocking: list[str] = []
        refusals: list[str] = []
        acceptance_criteria: Tuple[str, ...] = ()
        constraints: Tuple[str, ...] = ()
        inputs: Tuple[str, ...] = ()
        omni_result: Optional[StructuredStageResult] = None
        sigma_result: Optional[StructuredStageResult] = None
        sigma_admitted = False
        previous_stage: Optional[PromptStageName] = None
        # FORGE/SIGMA share one pinned repository snapshot and pass through
        # deterministic admission (engineering.py) before they can shape the
        # execution prompt.
        engineering = EngineeringCompilation(request.original_prompt, request.target_root)
        for stage in route:
            stage_context = None
            if stage in ENGINEERING_STAGES:
                engineering.seed(criteria=acceptance_criteria, constraints=constraints, inputs=inputs)
                stage_context = engineering.stage_context(stage, acceptance_criteria, previous_stage)
            elif stage is PromptStageName.META and omni_result is not None:
                # META critiques OMNI's structure, not only its rendering.
                stage_context = {"omniResult": omni_result.as_context()}
            result = self._runner.run(
                stage, request, self._provider, current_prompt=current_prompt, stage_context=stage_context
            )
            self.admit_stage_result(request, result)
            blocking.extend(result.blocking_questions)
            if stage in ENGINEERING_STAGES:
                step = engineering.admit(stage, current_prompt, result)
                added = tuple(item for item in step.acceptance_criteria if item not in acceptance_criteria)
                records.append(self._record(
                    stage, current_prompt, step.prompt, True, result=result,
                    criteria_added=added if step.admitted else (),
                    evidence_digest=step.evidence_digest,
                    status="admitted" if step.admitted else "refused",
                ))
                unresolved.extend(step.unresolved)
                blocking.extend(step.decision_requests)
                if not step.admitted:
                    refusals.append("%s output was not admitted" % stage.value)
                acceptance_criteria = step.acceptance_criteria
                constraints, inputs = step.constraints, step.inputs
                current_prompt = step.prompt
                if stage is PromptStageName.SIGMA:
                    sigma_result, sigma_admitted = result, step.admitted
                previous_stage = stage
                continue
            if stage is PromptStageName.META:
                # META critiques and learns from OMNI; it never rewrites the
                # execution prompt. What it adds is appended, so the executor
                # sees it and not only the verification contract (IC-06).
                next_prompt = append_review_additions(
                    current_prompt, criteria=result.success_criteria,
                    constraints=result.constraints, inputs=result.inputs,
                )
            else:
                next_prompt = render_execution_prompt(
                    current_prompt, result, original_prompt=request.original_prompt
                )
            # Conservation (IC-06): every stage only adds; an empty or shorter
            # list never retires an earlier criterion, constraint or input.
            added = tuple(
                item for item in _dedupe(acceptance_criteria + result.success_criteria)
                if item not in acceptance_criteria
            )
            acceptance_criteria = acceptance_criteria + added
            constraints = _dedupe(constraints + result.constraints)
            inputs = _dedupe(inputs + result.inputs)
            if stage is PromptStageName.OMNI:
                omni_result = result
            records.append(self._record(
                stage, current_prompt, next_prompt, True, result=result, criteria_added=added,
                status="admitted",
            ))
            unresolved.extend(result.ambiguities)
            current_prompt = next_prompt
            previous_stage = stage

        artifact = None
        if route.produces_sdr:
            artifact, sdr_validation, sdr_decisions = self._sdr_artifact(
                request, sigma_result if sigma_admitted else None,
                engineering.conserved, refused=sigma_result is not None and not sigma_admitted,
            )
            # Every validator blocker (blocked section, blocking open question,
            # open/proposed decision, irreversible assumption, reserved-decision
            # request) gates readiness, not only the lexical decision requests.
            blocking.extend(sdr_validation.blockers)
            if not sdr_validation.admitted:
                refusals.append("SDR not admitted")
                # SIGMA's deliverable is the SDR. Lexical admission of its
                # text alone must not leave the trace saying "admitted" when
                # the SDR it returned was refused (stage contract: "refused"
                # = output returned but not admitted, IC-03).
                records = [
                    replace(r, status="refused")
                    if r.stage is PromptStageName.SIGMA and r.status == "admitted" else r
                    for r in records
                ]
            unresolved.extend(sdr_validation.defects)

        # Lifecycle is computed by code, never by a model (IC-03, IC-14):
        # refused > blocked > preview > ready. Advisory ambiguities alone do
        # not block; blocking questions, open reserved decisions, a refused
        # stage, or an inadmissible SDR do.
        blocking_t = _dedupe(blocking)
        if refusals:
            status = STATUS_REFUSED
        elif blocking_t:
            status = STATUS_BLOCKED
        elif getattr(route, "preview", False):
            status = STATUS_DRAFT
        else:
            status = STATUS_READY
        return self._proposal(
            request,
            route,
            status=status,
            proposed_prompt=current_prompt,
            stage_records=tuple(records),
            requested_capabilities=request.requested_capabilities,
            unresolved_questions=_dedupe([*blocking_t, *unresolved]),
            verification_contract=PromptVerificationContract(acceptance_criteria),
            blocking_questions=blocking_t,
            artifact=artifact,
        )

    # -- governed three-pass protocol (capt.passes/1) ---------------------

    def _compile_governed(self, request: PromptCompileRequest) -> PromptCompileProposal:
        route = route_stages(request)
        if not route:
            # Enhancement OFF: the operator's own prompt, no compiler session.
            return self._proposal(request, route, status=STATUS_READY, proposed_prompt=request.original_prompt,
                                  stage_records=(), requested_capabilities=request.requested_capabilities)
        session = (json.loads(json.dumps(request.session)) if request.session is not None
                   else new_session(software_requested=request.mode == "software-development"))
        if request.session is None and request.pass_action != "start":
            raise AuthorityViolation("PROMPT_PROPOSAL_SESSION_REQUIRED")
        if (request.pass_action == "start" and getattr(route, "requires_clarification", False)
                and not session["answers"] and not session["questions"]):
            # IC-09: nothing to compile yet. Ask the operator; no provider call.
            question = ("What result do you want, and what should it apply to? "
                        "Describe it in your own words.")
            session["questions"].append({
                "id": "UQ-0-1", "pass": 0, "findingId": "router", "kind": "unknown", "question": question,
                "questionDigest": digest(question), "status": "open"})
            return self._governed_proposal(request, route, session, None, request.original_prompt)
        if self._runner is None or self._provider is None:
            return self._proposal(request, route, status=STATUS_UNAVAILABLE, proposed_prompt=request.original_prompt,
                                  stage_records=self._disabled_records(request, route),
                                  requested_capabilities=request.requested_capabilities)
        if (self._provider.endpoint_class == "remote" and not request.remote_compilation_authorized
                and not self._remote_compilation_authorized):
            raise AuthorityViolation("REMOTE_COMPILATION_NOT_AUTHORIZED")
        engine = PassEngine(self._runner, self._provider)
        corpus = operator_corpus(request.original_prompt, session)
        metering_before = dict(session["metering"])
        try:
            if request.pass_action in ("start", "resume"):
                if session["phase"] not in ("intent",):
                    raise AuthorityViolation("PROMPT_PROPOSAL_INTENT_PHASE_CLOSED: %s" % session["phase"])
                engine.run_intent(session, request)
                return self._governed_proposal(request, route, session, None, render_intent_prompt(
                    request.original_prompt, session))
            artifact, _engineering, prompt = engine.run_engineering(session, request, corpus)
        except AuthorityViolation:
            raise
        except Exception as exc:
            # G03: the working session is discarded (prior records stay as
            # persisted), but the failure keeps sanitized evidence of where it
            # stopped and what this attempt already spent.
            _annotate_failure(exc, engine, metering_before, session["metering"])
            raise
        if session.get("operatorEdits"):
            # QUAD Dogfood R2: the operator's edited wording stays the prompt; the
            # engineering content reaches the executor through the SDR handoff.
            prompt = render_intent_prompt(request.original_prompt, session)
        if artifact is not None and artifact.get("document") is not None:
            artifact = dict(artifact)
            artifact["dissent"] = dissent_lines(session)
            prompt = prompt + "\n\n" + sdr_handoff_block(artifact)
        return self._governed_proposal(request, route, session, artifact, prompt)

    def _governed_proposal(self, request, route, session, artifact, prompt) -> PromptCompileProposal:
        questions = open_questions(session)
        blockers = list(session["blockers"])
        if artifact is not None:
            blockers.extend(artifact.get("blockers") or [])
        if session["phase"] == "refused" or session["defects"]:
            status = STATUS_REFUSED
        elif questions:
            status = STATUS_CLARIFICATION
        elif session["phase"] == "intent_complete" and session["software"]["requested"] \
                and not session["software"]["enabled"]:
            status = STATUS_AWAITING_TOGGLE
        elif session["phase"] == "complete" and (artifact is None or artifact.get("status") != "valid"):
            status = STATUS_REFUSED if (artifact is None or artifact.get("status") == "invalid") else STATUS_BLOCKED
        elif blockers:
            status = STATUS_BLOCKED
        elif session["phase"] in ("intent_complete", "complete"):
            status = STATUS_READY
        else:
            status = STATUS_CLARIFICATION
        criteria = tuple(session["conservation"]["criteria"])
        if artifact is not None and artifact.get("document") is not None:
            criteria = _dedupe(criteria + verification_criteria_from_sdr(artifact))
        blocking = tuple(["%s: %s" % (q["id"], q["question"]) for q in questions] + blockers)
        unresolved = tuple(blocking) + tuple(session["defects"]) + tuple(
            "%s pass %d %s: %s" % (d["stage"], d["pass"], d["findingId"], d["detail"])
            for d in session["dissent"] if d["severity"] == "material")
        records = self._session_records(request, session)
        deliverables = tuple(getattr(route, "deliverables", ()) or ())
        if session["software"]["enabled"] and "software_design" not in deliverables:
            deliverables = deliverables + ("software_design",)
        stage_chain = tuple(r.stage for r in records) or route.stage_chain
        return PromptCompileProposal(
            status=status, original_prompt=request.original_prompt, proposed_prompt=prompt or request.original_prompt,
            stage_chain=stage_chain, stage_records=records,
            requested_capabilities=request.requested_capabilities,
            verification_contract=PromptVerificationContract(criteria),
            unresolved_questions=_dedupe(unresolved), rationale=route.rationale,
            blocking_questions=_dedupe(blocking), artifact=artifact, deliverables=deliverables,
            session=session,
        )

    def _session_records(self, request, session) -> Tuple[PromptStageRecord, ...]:
        """One durable record per stage that ran: first input, last output, final status."""
        out = []
        provider = self._provider or CompilerProvider("", "", "")
        for stage in PromptStageName:
            entries = [e for e in session["lineage"] if e["stage"] == stage.value]
            if not entries:
                continue
            failed = any(not (e.get("validation") or {"ok": True}).get("ok", True) for e in entries)
            criteria = [x for e in entries for x in (e.get("diff", {}).get("successCriteria", {}) or {}).get("added", [])]
            out.append(PromptStageRecord(
                stage=stage, version=STAGE_CONTRACT_VERSION + "+" + PROTOCOL, execution_enabled=True,
                input_digest=entries[0]["inputDigest"], output_digest=entries[-1]["outputDigest"],
                provider_id=provider.provider_id, model=provider.model, endpoint_class=provider.endpoint_class,
                summary="%d call(s); passes completed: %s" % (len(entries), max(e["passNo"] for e in entries)),
                acceptance_criteria_added=tuple(_dedupe(criteria))[:32],
                evidence_digest=next((e.get("evidenceDigest", "") for e in reversed(entries)
                                      if e.get("evidenceDigest")), ""),
                status="refused" if failed else "admitted",
                result_digest=digest([e["outputDigest"] for e in entries]),
            ))
        return tuple(out)

    @staticmethod
    def _sdr_artifact(request, sigma_result, conserved, *, refused):
        raw = sigma_result.sdr if sigma_result is not None else None
        extra_defects: list[str] = []
        if refused:
            extra_defects.append("[E-SDR-STAGE-REFUSED] SIGMA output was refused by admission; "
                                 "its SDR cannot be the deliverable")
        decisions: Tuple[str, ...] = ()
        if raw is not None:
            doc, _ = normalize_sdr(raw)
            lexical_defects, decisions = admit_sdr_text(request.original_prompt, sdr_strings(doc))
            extra_defects.extend(lexical_defects)
        artifact, validation = build_artifact(
            None if refused else raw,
            original_prompt=request.original_prompt,
            conserved_criteria=conserved["criteria"],
            conserved_constraints=conserved["constraints"],
            conserved_inputs=conserved["inputs"],
            extra_defects=extra_defects,
            extra_blockers=decisions,
        )
        if refused and extra_defects:
            artifact["defects"] = [*extra_defects, *artifact["defects"]]
            validation = type(validation)(defects=tuple(artifact["defects"]), blockers=validation.blockers)
            artifact["status"] = validation.status
        return artifact, validation, decisions

    @staticmethod
    def _requires_clarification(route: PromptRoute) -> bool:
        return bool(getattr(route, "requires_clarification", False))

    def _record(
        self,
        stage: PromptStageName,
        input_prompt: str,
        output_prompt: str,
        execution_enabled: bool,
        *,
        result: Optional[StructuredStageResult] = None,
        criteria_added: Tuple[str, ...] = (),
        evidence_digest: str = "",
        status: str = "not_run",
    ) -> PromptStageRecord:
        provider = self._provider or CompilerProvider("", "", "")
        return PromptStageRecord(
            stage=stage,
            version=STAGE_CONTRACT_VERSION,
            execution_enabled=execution_enabled,
            input_digest=digest(input_prompt),
            output_digest=digest(output_prompt),
            provider_id=provider.provider_id,
            model=provider.model,
            endpoint_class=provider.endpoint_class,
            summary=result.outcome if result is not None else "",
            assumptions=result.assumptions if result is not None else (),
            ambiguities=result.ambiguities if result is not None else (),
            constraints_added=result.constraints if result is not None else (),
            acceptance_criteria_added=tuple(criteria_added),
            evidence_digest=evidence_digest,
            status=status if execution_enabled else "not_run",
            result_digest=result.structured_digest() if result is not None else "",
            blocking_questions=result.blocking_questions if result is not None else (),
        )

    def _disabled_records(
        self,
        request: PromptCompileRequest,
        route: Iterable[PromptStageName],
    ) -> Tuple[PromptStageRecord, ...]:
        return tuple(
            self._record(stage, request.original_prompt, request.original_prompt, False)
            for stage in route
        )

    @staticmethod
    def _proposal(
        request: PromptCompileRequest,
        route: PromptRoute,
        *,
        status: str,
        proposed_prompt: str,
        stage_records: Tuple[PromptStageRecord, ...],
        requested_capabilities: Tuple[str, ...],
        unresolved_questions: Tuple[str, ...] = (),
        verification_contract: PromptVerificationContract = PromptVerificationContract(),
        blocking_questions: Tuple[str, ...] = (),
        artifact=None,
    ) -> PromptCompileProposal:
        return PromptCompileProposal(
            status=status,
            original_prompt=request.original_prompt,
            proposed_prompt=proposed_prompt,
            stage_chain=route.stage_chain,
            stage_records=stage_records,
            requested_capabilities=requested_capabilities,
            verification_contract=verification_contract,
            unresolved_questions=unresolved_questions,
            rationale=route.rationale,
            blocking_questions=blocking_questions,
            artifact=artifact,
            deliverables=tuple(getattr(route, "deliverables", ()) or ()),
        )


def _annotate_failure(exc: BaseException, engine: Any, before: Mapping[str, Any], after: Mapping[str, Any]) -> None:
    from .attempts import failure_code, metering_delta
    delta = metering_delta(before, after)
    failed_usage = getattr(exc, "capt_failed_call_usage", None)
    if failed_usage is not None:
        rin, rout, _src, cost = failed_usage
        delta["reportedCalls"] += 1
        delta["reportedInputTokens"] += int(rin or 0)
        delta["reportedOutputTokens"] += int(rout or 0)
        if cost is not None:
            delta["costUsd"] = round((delta["costUsd"] or 0.0) + float(cost), 8)
    step = engine.current_step or {}
    transport = getattr(exc, "capt_transport", None)
    if transport is None:
        # Raised after the last dispatch returned (parse/validate), or before any.
        transport = "completed" if delta["providerCalls"] else "not_dispatched"
    try:
        exc.capt_failure = {  # type: ignore[attr-defined]
            "code": failure_code(exc), "stage": step.get("stage"), "step": step.get("step"),
            "passNo": step.get("passNo"), "transport": transport,
            "failedCallUsageKnown": failed_usage is not None, "attemptMetering": delta,
        }
    except AttributeError:
        pass

