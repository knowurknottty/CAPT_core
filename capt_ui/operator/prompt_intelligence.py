"""Inspectable, local prompt-enhancement contracts for CAPT operator surfaces.

This module is deliberately presentation-side and deterministic.  It proposes a
bounded draft; RuntimeService remains the sole authority for dispatch, evidence,
and lifecycle state.  The proposal can require explicit human approval.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

ENGINES = ("OFF", "AUTO", "OMNI", "META", "FORGE", "SIGMA")
RESPONSE_MODES = ("MAX", "SPOCK", "CAVE CAPT", "MIN")
CONTEXT_BUDGETS = tuple(range(32_000, 256_001, 32_000))


@dataclass(frozen=True)
class PromptProposal:
    engine: str
    optimized_prompt: str
    rationale: str
    questions: List[str]
    stage_chain: Tuple[str, ...] = ()


_PREVIEW_SUFFIX = {
    "OMNI": "\n\nState the target, constraints, and a verifiable success criterion before acting.",
    "META": "\n\nPreserve the stated intent. Return the requested artifact in an inspectable format and label uncertainty.",
    "FORGE": "\n\nDefine scope, acceptance tests, authority boundaries, and evidence before claiming completion.",
    "SIGMA": "\n\nReconcile constraints explicitly; choose the smallest solution that satisfies them and identify unresolved tradeoffs.",
}


def inspect_prompt(raw: str, requested_engine: str = "AUTO", mode: str = "normal") -> PromptProposal:
    """Return a bounded, explainable local preview without inventing user intent.

    Routing is delegated to the runtime router (``route_stages``) so the
    preview can never name a different stage chain than RuntimeService will
    run. An earlier, independent keyword table here sent "fix"/"test"
    prompts to FORGE even outside Development Mode, where the runtime routes
    them to OMNI/META.
    """
    from capt_runtime.prompt_compiler.models import PromptCompileRequest
    from capt_runtime.prompt_compiler.router import route_stages

    text = raw.strip()
    requested = str(requested_engine).upper()
    if requested not in ENGINES:
        raise ValueError("unknown prompt enhancement engine")
    if not text:
        return PromptProposal(requested, text, "Empty prompt.", ["What outcome should the work produce?"])
    route = route_stages(PromptCompileRequest(
        original_prompt=text, target_root="", requested_engine=requested, mode=mode,
    ))
    chain = tuple(stage.value for stage in route)
    if not chain:
        return PromptProposal("OFF", text, "Enhancement disabled by operator.", [], ())
    engine = chain[-1]
    if getattr(route, "requires_clarification", False):
        return PromptProposal(
            engine, text, route.rationale,
            ["What outcome should the work produce?",
             "What artifact or success criterion should CAPT use?"],
            chain,
        )
    return PromptProposal(engine, text + _PREVIEW_SUFFIX[engine], route.rationale, [], chain)


class PromptPreferences:
    """Small local preference store; it contains no provider credentials or prompts."""
    def __init__(self, config_dir: Optional[Path] = None) -> None:
        base = config_dir or Path(os.environ.get("CAPT_SOLO_HOME") or os.environ.get("CAPT_STATE_DIR") or Path.home() / ".capt") / "ui"
        base.mkdir(parents=True, exist_ok=True)
        self._file = base / "prompt-preferences.json"
        self._data: Dict[str, object] = {"responseMode": "SPOCK", "contextBudget": 32_000, "humanVerificationRequired": True}
        try:
            loaded = json.loads(self._file.read_text())
            if isinstance(loaded, dict):
                self._data.update(loaded)
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            # Corrupt or unreadable preferences fall back to defaults; _validate
            # below re-establishes every invariant. No prompt data lives here.
            pass
        self._validate()

    def _validate(self) -> None:
        if self._data.get("responseMode") not in RESPONSE_MODES:
            self._data["responseMode"] = "SPOCK"
        if type(self._data.get("contextBudget")) is not int or self._data["contextBudget"] <= 0:
            self._data["contextBudget"] = 32_000
        self._data["humanVerificationRequired"] = bool(self._data.get("humanVerificationRequired", True))

    @property
    def response_mode(self) -> str:
        return str(self._data["responseMode"])

    @property
    def context_budget(self) -> int:
        return int(self._data["contextBudget"])

    @property
    def human_verification_required(self) -> bool:
        return bool(self._data["humanVerificationRequired"])

    def set(self, *, response_mode: str, context_budget: int, human_verification_required: bool) -> None:
        self._data = {"responseMode": response_mode, "contextBudget": context_budget, "humanVerificationRequired": human_verification_required}
        self._validate()
        # Atomic replace: a crash mid-write must not leave truncated JSON.
        tmp = self._file.with_name(self._file.name + ".tmp")
        tmp.write_text(json.dumps(self._data, indent=2, sort_keys=True))
        os.replace(tmp, self._file)
