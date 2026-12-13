"""Operator policy for Prompt Intelligence compiler resource limits (G03).

Replaces the hard-coded $0.01 session ceiling. Local limits (requests, tokens)
and hosted spend controls are separate sections. A hosted (paid) compiler
route runs only when the operator names that exact provider/model with a
session spend ceiling and declared token prices; nothing is inherited from a
global allowance and missing configuration never means unlimited spend.

File: ``<ui config dir>/prompt-compiler-policy.json``::

    {
      "schema": "capt.prompt-compiler-policy/1",
      "local":  {"maxRequestsPerSession": 32, "maxTokensPerSession": 1000000},
      "hosted": [
        {"provider": "deepseek", "model": "deepseek-chat",
         "maxCostUsdPerSession": 0.05, "maxRequestsPerSession": 32,
         "maxTokensPerSession": 1000000,
         "inputUsdPerMillionTokens": 0.27, "outputUsdPerMillionTokens": 1.10}
      ]
    }

Validate a file: ``python3 -m desktop.prompt_compiler_policy check <file>``.
"""
from __future__ import annotations

import json
import math
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Optional

POLICY_FILE = "prompt-compiler-policy.json"
POLICY_SCHEMA = "capt.prompt-compiler-policy/1"

# Defaults apply to LOCAL (loopback, unbilled) compilers only.
DEFAULT_LOCAL_MAX_REQUESTS = 32
DEFAULT_LOCAL_MAX_TOKENS = 1_000_000
# Validation bounds, not allowances: a value outside them is rejected.
HARD_MAX_COST_USD_PER_SESSION = 5.0
HARD_MAX_REQUESTS_PER_SESSION = 256
HARD_MAX_TOKENS_PER_SESSION = 10_000_000
HARD_MAX_USD_PER_MILLION_TOKENS = 1_000.0

_LOCAL_KEYS = {"maxRequestsPerSession", "maxTokensPerSession"}
_HOSTED_KEYS = {"provider", "model", "maxCostUsdPerSession", "maxRequestsPerSession", "maxTokensPerSession",
                "inputUsdPerMillionTokens", "outputUsdPerMillionTokens"}
_HOSTED_REQUIRED = {"provider", "model", "maxCostUsdPerSession", "inputUsdPerMillionTokens",
                    "outputUsdPerMillionTokens"}


class CompilerPolicyError(ValueError):
    """Pre-transport policy refusal. ``code`` is safe to persist."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(code + ": " + message)
        self.code = code
        self.capt_transport = "not_dispatched"


@dataclass(frozen=True)
class CompilerLimits:
    route: str                    # "local" or "hosted:<provider>/<model>"
    max_requests: int
    max_tokens: int
    max_cost_usd: Optional[float]  # None for local (unbilled) routes
    pricing: Optional[tuple]       # (input, output) USD per million tokens


def _int(value: Any, key: str, hard_max: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0 or value > hard_max:
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "%s must be an integer in 1..%d" % (key, hard_max))
    return value


def _num(value: Any, key: str, hard_max: float, *, positive: bool) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) \
            or value < 0 or (positive and value == 0) or value > hard_max:
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "%s must be a finite number in %s..%s"
                                  % (key, "(0" if positive else "[0", hard_max))
    return float(value)


def validate_policy(doc: Any) -> dict:
    """Strict validation; returns a normalized policy or raises CompilerPolicyError."""
    if not isinstance(doc, Mapping) or doc.get("schema") != POLICY_SCHEMA:
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "schema must be " + POLICY_SCHEMA)
    unknown = set(doc) - {"schema", "local", "hosted"}
    if unknown:
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "unknown keys: " + ", ".join(sorted(unknown)))
    local = doc.get("local", {})
    if not isinstance(local, Mapping) or set(local) - _LOCAL_KEYS:
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "local accepts only " + ", ".join(sorted(_LOCAL_KEYS)))
    out = {"local": {
        "maxRequestsPerSession": _int(local.get("maxRequestsPerSession", DEFAULT_LOCAL_MAX_REQUESTS),
                                      "local.maxRequestsPerSession", HARD_MAX_REQUESTS_PER_SESSION),
        "maxTokensPerSession": _int(local.get("maxTokensPerSession", DEFAULT_LOCAL_MAX_TOKENS),
                                    "local.maxTokensPerSession", HARD_MAX_TOKENS_PER_SESSION),
    }, "hosted": []}
    hosted = doc.get("hosted", [])
    if not isinstance(hosted, list):
        raise CompilerPolicyError("COMPILER_POLICY_INVALID", "hosted must be a list")
    seen = set()
    for i, entry in enumerate(hosted):
        where = "hosted[%d]" % i
        if not isinstance(entry, Mapping) or set(entry) - _HOSTED_KEYS or _HOSTED_REQUIRED - set(entry):
            raise CompilerPolicyError("COMPILER_POLICY_INVALID", "%s requires %s and accepts only %s" % (
                where, ", ".join(sorted(_HOSTED_REQUIRED)), ", ".join(sorted(_HOSTED_KEYS))))
        provider, model = entry["provider"], entry["model"]
        if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model \
                or "*" in provider + model:
            raise CompilerPolicyError("COMPILER_POLICY_INVALID", where + " needs an exact provider and model")
        if (provider, model) in seen:
            raise CompilerPolicyError("COMPILER_POLICY_INVALID", where + " duplicates a route")
        seen.add((provider, model))
        out["hosted"].append({
            "provider": provider, "model": model,
            "maxCostUsdPerSession": _num(entry["maxCostUsdPerSession"], where + ".maxCostUsdPerSession",
                                         HARD_MAX_COST_USD_PER_SESSION, positive=True),
            "maxRequestsPerSession": _int(entry.get("maxRequestsPerSession", DEFAULT_LOCAL_MAX_REQUESTS),
                                          where + ".maxRequestsPerSession", HARD_MAX_REQUESTS_PER_SESSION),
            "maxTokensPerSession": _int(entry.get("maxTokensPerSession", DEFAULT_LOCAL_MAX_TOKENS),
                                        where + ".maxTokensPerSession", HARD_MAX_TOKENS_PER_SESSION),
            "inputUsdPerMillionTokens": _num(entry["inputUsdPerMillionTokens"], where + ".inputUsdPerMillionTokens",
                                             HARD_MAX_USD_PER_MILLION_TOKENS, positive=False),
            "outputUsdPerMillionTokens": _num(entry["outputUsdPerMillionTokens"],
                                              where + ".outputUsdPerMillionTokens",
                                              HARD_MAX_USD_PER_MILLION_TOKENS, positive=False),
        })
    return out


def load_policy(ui_config_dir: Optional[Path]) -> Optional[dict]:
    """None when no policy file exists; raises on an unreadable or invalid file."""
    if ui_config_dir is None:
        return None
    path = Path(ui_config_dir) / POLICY_FILE
    if not path.exists():
        return None
    try:
        doc = json.loads(path.read_text())
    except (OSError, ValueError, TypeError):
        raise CompilerPolicyError("COMPILER_POLICY_UNREADABLE", "policy file is not readable JSON") from None
    return validate_policy(doc)


def limits_for(endpoint_class: str, provider_id: str, model: str, ui_config_dir: Optional[Path]) -> CompilerLimits:
    """Limits for the selected route. Hosted routes fail closed without an exact entry."""
    policy = load_policy(ui_config_dir)
    if endpoint_class == "local":
        local = (policy or {}).get("local") or {"maxRequestsPerSession": DEFAULT_LOCAL_MAX_REQUESTS,
                                                "maxTokensPerSession": DEFAULT_LOCAL_MAX_TOKENS}
        return CompilerLimits("local", local["maxRequestsPerSession"], local["maxTokensPerSession"], None, None)
    for entry in (policy or {}).get("hosted") or []:
        if entry["provider"] == provider_id and entry["model"] == model:
            return CompilerLimits(
                "hosted:%s/%s" % (provider_id, model), entry["maxRequestsPerSession"], entry["maxTokensPerSession"],
                entry["maxCostUsdPerSession"],
                (entry["inputUsdPerMillionTokens"], entry["outputUsdPerMillionTokens"]))
    raise CompilerPolicyError("HOSTED_COMPILER_SPEND_POLICY_MISSING",
                              "no hosted spend policy for the selected compiler route")


def main(argv: list) -> int:
    if len(argv) != 2 or argv[0] != "check":
        print("usage: python3 -m desktop.prompt_compiler_policy check <policy.json>", file=sys.stderr)
        return 2
    try:
        policy = validate_policy(json.loads(Path(argv[1]).read_text()))
    except CompilerPolicyError as exc:
        print(exc.code + ": " + str(exc).split(": ", 1)[-1], file=sys.stderr)
        return 1
    except (OSError, ValueError) as exc:
        print("COMPILER_POLICY_UNREADABLE: " + type(exc).__name__, file=sys.stderr)
        return 1
    print(json.dumps(policy, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
