"""Deterministic routing for Prompt Intelligence stages."""
from __future__ import annotations

import re
from typing import Tuple

from .models import PromptCompileRequest, PromptStageName


class PromptRoute(tuple):
    """Ordered stage chain plus routing explanation.

    ``requires_clarification`` is an explicit flag. It replaces an earlier
    substring test on the human-readable rationale, which silently changed
    behavior whenever the wording of a rationale changed.
    """

    def __new__(
        cls,
        stages: Tuple[PromptStageName, ...],
        rationale: str,
        *,
        requires_clarification: bool = False,
    ) -> "PromptRoute":
        value = tuple.__new__(cls, stages)
        value.rationale = rationale
        value.requires_clarification = bool(requires_clarification)
        return value

    @property
    def stage_chain(self) -> Tuple[PromptStageName, ...]:
        return tuple(self)


_TOKEN = re.compile(r"[a-z0-9][a-z0-9_+-]*")
_INFLECTION_SUFFIXES = ("", "s", "es", "ed", "d", "ing")


def _tokens(prompt: str) -> frozenset[str]:
    return frozenset(_TOKEN.findall(prompt.lower()))


def _inflections(word: str) -> frozenset[str]:
    """Regular English inflections of ``word``.

    Matching is on whole tokens, never substrings: the previous substring test
    let "latest" satisfy "test", "prefix" satisfy "fix", and "planet" satisfy
    "plan", so vague prompts skipped clarification.
    """
    forms = {word + suffix for suffix in _INFLECTION_SUFFIXES}
    if word.endswith("e"):  # write -> writing, code -> coded/coding
        forms |= {word[:-1] + suffix for suffix in ("ing", "ed")}
    if word.endswith("y") and len(word) > 2 and word[-2] not in "aeiou":  # apply -> applies/applied
        forms |= {word[:-1] + "ies", word[:-1] + "ied"}
    if len(word) >= 3 and word[-1] not in "aeiouwxy" and word[-2] in "aeiou" and word[-3] not in "aeiou":
        forms |= {word + word[-1] + suffix for suffix in ("ing", "ed")}  # map -> mapping
    return frozenset(forms)


def _expand(words: Tuple[str, ...]) -> frozenset[str]:
    out: set[str] = set()
    for word in words:
        out |= _inflections(word)
    return frozenset(out)


_TASK_SIGNALS = _expand((
    "answer", "analyze", "analyse", "analysis", "audit", "build", "check", "code", "compare",
    "evaluate", "explain", "file", "find", "fix", "identify", "implement",
    "inspect", "list", "map", "match", "plan", "rank", "report", "research",
    "review", "show", "summarize", "summarise", "summary", "test", "write", "craft", "draft",
    "design", "create", "generate", "compose", "produce",
)) | frozenset({"wrote", "written", "built", "found", "shown"})


def _underspecified(prompt: str) -> bool:
    if len(prompt.split()) < 4:
        return True
    return not (_tokens(prompt) & _TASK_SIGNALS)


def _software_work(prompt: str) -> bool:
    # Require actionable engineering intent; mentions of software do not count.
    lower = prompt.lower()
    tokens = _tokens(prompt)
    # A document *about* software remains a writing task, even if Dev Mode
    # is enabled. A technical noun is not an engineering instruction.
    document_outputs = {
        "whitepaper", "report", "article", "essay", "post", "deck",
        "slides", "presentation", "summary", "overview", "explainer",
        "announcement", "pitch", "memo",
    }
    document_actions = {
        "write", "craft", "draft", "create", "generate", "produce",
        "design", "compose", "prepare",
    }
    if tokens & document_outputs and tokens & document_actions:
        return False
    engineering_targets = {
        "repo", "repository", "code", "software", "app", "api",
        "function", "module", "package", "compiler", "runtime",
        "test", "tests", "bug", "script", "endpoint", "provider",
        "frontend", "backend", "plugin",
    }
    strong_actions = {
        "implement", "debug", "fix", "refactor", "patch",
        "test", "deploy", "compile", "repair", "regress",
    }
    creation_targets = {
        "app", "api", "function", "module", "package", "script",
        "endpoint", "frontend", "backend", "plugin", "tests",
        "test", "repository", "repo",
    }
    creation_actions = {"build", "develop", "create", "write", "code"}
    review_actions = {"review", "audit", "inspect"}
    review_targets = {"repo", "repository", "code", "module", "package"}
    strong_actions_f = _expand(tuple(strong_actions))
    creation_actions_f = _expand(tuple(creation_actions)) | {"built", "wrote", "written"}
    review_actions_f = _expand(tuple(review_actions))
    return (
        (bool(tokens & strong_actions_f) and bool(tokens & engineering_targets))
        or (bool(tokens & creation_actions_f) and bool(tokens & creation_targets))
        or (bool(tokens & review_actions_f) and bool(tokens & review_targets))
        or ("pull request" in lower and bool(tokens & review_actions_f))
    )


def route_stages(request: PromptCompileRequest) -> PromptRoute:
    if request.requested_engine == "OFF":
        return PromptRoute((), "Prompt Intelligence is disabled by operator policy.")
    development_task = (
        request.mode == "software-development"
        and _software_work(request.original_prompt)
    )
    if request.requested_engine in ("FORGE", "SIGMA") and not development_task:
        raise ValueError("FORGE_SIGMA_REQUIRE_DEVELOPMENT_TASK_AND_MODE")
    if request.requested_engine == "META":
        # META critiques an OMNI compilation; with nothing to observe it would
        # emit free-floating criteria that replace no contract at all.
        return PromptRoute(
            (PromptStageName.OMNI, PromptStageName.META),
            "META selected explicitly; META reviews an OMNI compilation, so OMNI runs first.",
        )
    if request.requested_engine != "AUTO":
        stage = PromptStageName(request.requested_engine)
        return PromptRoute((stage,), "Stage selected explicitly by operator policy.")
    if _underspecified(request.original_prompt):
        return PromptRoute(
            (PromptStageName.OMNI,),
            "Input is underspecified; clarification is required before an execution contract can be drafted.",
            requires_clarification=True,
        )
    if development_task:
        return PromptRoute(
            (PromptStageName.OMNI, PromptStageName.META, PromptStageName.FORGE, PromptStageName.SIGMA),
            "Development Mode and an actionable software task select OMNI/META/FORGE/SIGMA.",
        )
    return PromptRoute(
        (PromptStageName.OMNI, PromptStageName.META),
        "Substantive general tasks use OMNI/META only; FORGE/SIGMA require Development Mode and software-development intent.",
    )
