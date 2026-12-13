"""Deterministic routing for Prompt Intelligence stages."""
from __future__ import annotations

import re
from typing import Tuple

from .models import PromptCompileRequest, PromptStageName


class PromptRoute(tuple):
    """Ordered stage chain plus routing explanation.

    ``requires_clarification`` is an explicit flag. It replaces an earlier
    substring test on the human-readable rationale, which silently changed
    behavior whenever the wording of a rationale changed. ``preview`` marks
    an explicit single engineering stage: useful analysis, never an
    approvable enhanced artifact. ``deliverables`` names what the request
    asks for (``software_design``, ``document:<noun>``, or ``standard``).
    """

    def __new__(
        cls,
        stages: Tuple[PromptStageName, ...],
        rationale: str,
        *,
        requires_clarification: bool = False,
        preview: bool = False,
        deliverables: Tuple[str, ...] = (),
    ) -> "PromptRoute":
        value = tuple.__new__(cls, stages)
        value.rationale = rationale
        value.requires_clarification = bool(requires_clarification)
        value.preview = bool(preview)
        value.deliverables = tuple(deliverables)
        return value

    @property
    def stage_chain(self) -> Tuple[PromptStageName, ...]:
        return tuple(self)

    @property
    def produces_sdr(self) -> bool:
        return "software_design" in self.deliverables and PromptStageName.SIGMA in self and not self.preview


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
    "design", "create", "generate", "compose", "produce", "make", "improve", "rewrite", "refine",
    "sharpen", "enhance", "edit", "translate", "convert", "book", "track", "schedule", "log",
    "merge", "update", "add", "remove", "delete", "rename", "move", "split", "combine", "clean",
    "optimize", "optimise", "parse", "validate", "configure", "install", "upgrade", "port",
    "document", "organize", "organise", "sort", "filter", "extract", "outline", "describe",
)) | frozenset({"wrote", "written", "built", "found", "shown"})


_STOPWORDS = frozenset({
    "a", "an", "the", "it", "this", "that", "these", "those", "them", "me", "my", "our", "us", "we",
    "i", "you", "your", "please", "now", "just", "some", "something", "stuff", "thing", "things",
    "to", "of", "for", "and", "or", "on", "in", "at", "with", "can", "could", "would", "do", "be",
    "is", "are", "all", "any", "up", "out", "again", "here", "there",
})
# A need statement ("my boss wants something so the team can book rooms")
# is a request even without an imperative verb.
_NEED_PHRASE = re.compile(
    r"(?i)\b(?:need|needs|want|wants|would\s+like)\b.{0,60}?\b(?:something|a\s+way|a\s+tool|an?\s+app|a\s+system|software|a\s+service)\b"
    r"|\bso\s+(?:that\s+)?(?:the\s+|our\s+|my\s+)?(?:team|users?|staff|people|customers|we|i)\s+can\b"
)


def _underspecified(prompt: str) -> bool:
    """True when the prompt names no actionable task and no stated need (IC-09).

    Word count is not the test: "Fix parser crash" is specified, "fix it"
    is not (its only object is a pronoun), and a long prompt with no task or
    need ("the latest planet decoding shower") is not.
    """
    tokens = _tokens(prompt)
    if _NEED_PHRASE.search(prompt):
        return False
    signals = tokens & (_TASK_SIGNALS | _PRODUCT_NOUNS)
    if not signals:
        return True
    content = tokens - signals - _STOPWORDS
    return not content


_CLAUSE_SPLIT = re.compile(r"(?i)\s*(?:[,;:.!?]+|\band\s+then\b|\bthen\b|\band\b|\balso\b|\bplus\b)\s*")
_LEADING_POLITE = re.compile(
    r"(?i)^(?:please\s+|kindly\s+|(?:can|could|would|will)\s+you\s+(?:please\s+)?|help\s+me\s+|"
    r"i\s+(?:need|want)\s+you\s+to\s+|we\s+need\s+to\s+|let'?s\s+|go\s+ahead\s+and\s+)+"
)
_DOCUMENT_OUTPUTS = frozenset({
    "whitepaper", "report", "article", "essay", "post", "deck", "slides", "presentation", "summary",
    "overview", "explainer", "announcement", "pitch", "memo", "guide", "letter", "documentation",
    "manual", "readme", "email", "blog",
})
_DOCUMENT_ACTIONS = _expand(("write", "craft", "draft", "create", "generate", "produce", "compose", "prepare"))
_ENGINEERING_TARGETS = frozenset({
    "repo", "repository", "code", "codebase", "software", "app", "application", "api", "function",
    "module", "package", "compiler", "runtime", "test", "tests", "bug", "bugs", "script", "endpoint",
    "provider", "frontend", "backend", "plugin", "parser", "crash", "tracker", "tool", "system",
    "service", "website", "site", "bot", "cli", "library", "dashboard", "integration", "feature",
    "database", "schema", "server", "client", "pipeline",
})
_STRONG_ACTIONS = _expand(("implement", "debug", "fix", "refactor", "patch", "test", "deploy",
                           "compile", "repair", "regress", "migrate", "integrate"))
_CREATION_ACTIONS = _expand(("build", "develop", "create", "write", "code", "make")) | {"built", "wrote", "written", "made"}
_REVIEW_ACTIONS = _expand(("review", "audit", "inspect"))
_REVIEW_TARGETS = frozenset({"repo", "repository", "code", "codebase", "module", "package", "pr"})
# A bare product description ("simple to-do web app just for me") is a
# design request in Development Mode even without an imperative verb.
_PRODUCT_NOUNS = frozenset({
    "app", "application", "website", "tracker", "bot", "dashboard", "tool", "system", "service",
    "cli", "plugin", "extension", "api",
})
_DESIGN_DOC = re.compile(
    r"(?i)\b(?:design\s+(?:doc|docs|document|spec|specification)|software\s+design\s+requirements|"
    r"(?:technical|software)\s+spec(?:ification)?|requirements\s+(?:doc|document|spec(?:ification)?)|SDR)\b"
)


def _clauses(prompt: str) -> Tuple[str, ...]:
    return tuple(part for part in (_LEADING_POLITE.sub("", c.strip()) for c in _CLAUSE_SPLIT.split(prompt)) if part)


def _classify(prompt: str) -> Tuple[bool, Tuple[str, ...]]:
    """(engineering intent, document deliverables) from imperative clauses.

    A clause is imperative when its first word is an action verb. Document
    clauses ("write a deployment report") name a document deliverable; they
    no longer veto an engineering clause in the same request (IC-02), and a
    technical noun inside a document clause is still not an engineering
    instruction ("write a whitepaper about the API").
    """
    engineering_verb = False
    targets_outside_documents = False
    documents: list[str] = []
    for clause in _clauses(prompt):
        words = _TOKEN.findall(clause.lower())
        if not words:
            continue
        tokens = frozenset(words)
        first = words[0]
        # A lone word ("tests" in "about the API, code, tests") is a list
        # item, not an imperative clause.
        imperative = len(words) >= 2
        doc_nouns = sorted(tokens & _DOCUMENT_OUTPUTS)
        if imperative and doc_nouns and (first in _DOCUMENT_ACTIONS or first in _CREATION_ACTIONS):
            documents.extend("document:" + noun for noun in doc_nouns)
            continue
        if tokens & _ENGINEERING_TARGETS or tokens & _REVIEW_TARGETS:
            targets_outside_documents = True
        if imperative and (first in _STRONG_ACTIONS or first in _CREATION_ACTIONS):
            engineering_verb = True
        if imperative and first in _REVIEW_ACTIONS and tokens & _REVIEW_TARGETS:
            engineering_verb = True
    lower = prompt.lower()
    if "pull request" in lower and _tokens(prompt) & _REVIEW_ACTIONS:
        return True, tuple(dict.fromkeys(documents))
    return engineering_verb and targets_outside_documents, tuple(dict.fromkeys(documents))


_QUESTION_WORDS = frozenset({"what", "which", "who", "why", "how", "when", "where", "is", "are", "does", "do", "should"})


def _product_description(prompt: str, documents: Tuple[str, ...]) -> bool:
    """A non-imperative description of a product to build."""
    if documents:
        return False
    words = _TOKEN.findall(prompt.lower())
    if prompt.rstrip().endswith("?") or (words and words[0] in _QUESTION_WORDS):
        return False  # a question about products is an information request
    if not words or words[0] in _DOCUMENT_ACTIONS | _CREATION_ACTIONS | _STRONG_ACTIONS | _REVIEW_ACTIONS:
        return False
    return bool(frozenset(words) & _PRODUCT_NOUNS)


def _software_work(prompt: str) -> bool:
    engineering, documents = _classify(prompt)
    return (
        engineering
        or bool(_DESIGN_DOC.search(prompt))
        or bool(_NEED_PHRASE.search(prompt))
        or _product_description(prompt, documents)
    )


def _deliverables(prompt: str, development_task: bool) -> Tuple[str, ...]:
    engineering, documents = _classify(prompt)
    out: list[str] = []
    if development_task:
        out.append("software_design")
    elif engineering and documents:
        # Standard mode never designs software, but a mixed request ("build X
        # and write a guide") still asks for the build. Recording only the
        # document would silently drop a deliverable (IC-02 conservation).
        out.append("standard")
    out.extend(documents)
    return tuple(out) or ("standard",)


def route_stages(request: PromptCompileRequest) -> PromptRoute:
    if request.requested_engine == "OFF":
        return PromptRoute((), "Prompt Intelligence is disabled by operator policy.")
    development_task = (
        request.mode == "software-development"
        and _software_work(request.original_prompt)
    )
    deliverables = _deliverables(request.original_prompt, development_task)
    explicit = request.requested_engine
    if _underspecified(request.original_prompt):
        # Explicit stage selection does not bypass the clarification gate
        # (IC-09, B5): nothing is dispatched, nothing can become ready.
        if explicit in ("AUTO", "OMNI"):
            chain: Tuple[PromptStageName, ...] = (PromptStageName.OMNI,)
        elif explicit == "META":
            chain = (PromptStageName.OMNI, PromptStageName.META)
        else:
            chain = (PromptStageName(explicit),)
        return PromptRoute(
            chain,
            "Input is underspecified; clarification is required before an execution contract can be drafted.",
            requires_clarification=True,
            deliverables=deliverables,
        )
    if explicit in ("FORGE", "SIGMA") and not development_task:
        raise ValueError("FORGE_SIGMA_REQUIRE_DEVELOPMENT_TASK_AND_MODE")
    if explicit == "META":
        # META critiques an OMNI compilation; with nothing to observe it would
        # emit free-floating criteria that replace no contract at all.
        return PromptRoute(
            (PromptStageName.OMNI, PromptStageName.META),
            "META selected explicitly; META reviews an OMNI compilation, so OMNI runs first.",
            deliverables=deliverables,
        )
    if explicit in ("FORGE", "SIGMA"):
        return PromptRoute(
            (PromptStageName(explicit),),
            "%s selected explicitly: an isolated stage preview, not a complete compilation; "
            "it cannot produce an approvable enhanced artifact." % explicit,
            preview=True,
            deliverables=deliverables,
        )
    if explicit == "OMNI":
        return PromptRoute((PromptStageName.OMNI,), "Stage selected explicitly by operator policy.",
                           deliverables=deliverables)
    if development_task:
        return PromptRoute(
            (PromptStageName.OMNI, PromptStageName.META, PromptStageName.FORGE, PromptStageName.SIGMA),
            "Development Mode and a software task or design request select OMNI/META/FORGE/SIGMA; "
            "SIGMA must deliver a populated SDR.",
            deliverables=deliverables,
        )
    return PromptRoute(
        (PromptStageName.OMNI, PromptStageName.META),
        "Substantive general tasks use OMNI/META only; FORGE/SIGMA require Development Mode and software-development intent.",
        deliverables=deliverables,
    )
