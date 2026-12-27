"""Bounded transport observations, not billing proof or completion authority."""
from __future__ import annotations

import math
import re

_ID = re.compile(r"gen-[0-9A-Za-z_-]{1,120}\Z")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}\Z")
STAGES = {"reserved": 0, "headers": 1, "body": 2, "accounting": 3, "usage": 4}
MAX_RESPONSE_BYTES = 96 * 1024 * 1024  # permits existing 64 MiB binary image in base64


def generation_id(value):
    # Only canonical OpenRouter generation identifiers; no arbitrary headers,
    # URLs, credentials or provider error strings.
    return value if isinstance(value, str) and _ID.fullmatch(value) else None


def token_count(value):
    return value if type(value) is int and 0 <= value <= 2**53-1 else None


def reported_cost(value):
    return float(value) if type(value) in (int, float) and 0 <= value <= 1e9 and math.isfinite(value) else None


def snapshot(stage, *, generation=None, byte_count=0, digest=None, prompt=None,
             completion=None, cost=None, identity_conflict=False):
    if (stage not in STAGES or type(byte_count) is not int
            or not 0 <= byte_count <= MAX_RESPONSE_BYTES
            or (digest is not None and (not isinstance(digest, str) or not _DIGEST.fullmatch(digest)))):
        raise ValueError("PROVIDER_ATTEMPT_OBSERVATION_INVALID")
    if (byte_count > 0) != (digest is not None):
        raise ValueError("PROVIDER_ATTEMPT_DIGEST_INVALID")
    if stage in ("reserved", "headers") and byte_count:
        raise ValueError("PROVIDER_ATTEMPT_STAGE_INVALID")
    if stage not in ("accounting", "usage") and any(x is not None for x in (prompt, completion, cost)):
        raise ValueError("PROVIDER_ATTEMPT_STAGE_INVALID")
    if type(identity_conflict) is not bool or (identity_conflict and stage != "usage"):
        raise ValueError("PROVIDER_ATTEMPT_STAGE_INVALID")
    if stage == "reserved" and generation is not None:
        raise ValueError("PROVIDER_ATTEMPT_STAGE_INVALID")
    return {"stage": stage, "generationId": generation_id(generation),
            "responseBytesObserved": byte_count, "responsePrefixDigest": digest,
            "reportedPromptTokens": token_count(prompt),
            "reportedCompletionTokens": token_count(completion),
            "reportedCostUsd": reported_cost(cost), "identityConflict": identity_conflict}


def summarize(attempts, *, reserved):
    """Totals are known reported amounts only, never zero-liability claims."""
    items = list(attempts)
    costs = [x["reportedCostUsd"] for x in items if x["reportedCostUsd"] is not None]
    prompts = [x["reportedPromptTokens"] for x in items if x["reportedPromptTokens"] is not None]
    completions = [x["reportedCompletionTokens"] for x in items if x["reportedCompletionTokens"] is not None]
    known_count = type(reserved) is int and reserved >= len(items)
    return {
        "physicalRequestsReserved": reserved if known_count else None,
        "physicalRequestCountKnown": known_count,
        "requestsWithoutObservation": reserved - len(items) if known_count else None,
        "observedResponses": len([x for x in items if x["stage"] != "reserved"]),
        "completeUsageObservations": len([x for x in items if x["stage"] == "usage"]),
        "interruptedAccountingObservations": len([x for x in items if x["stage"] == "accounting"]),
        "reportedPromptTokens": sum(prompts) if prompts else None,
        "reportedCompletionTokens": sum(completions) if completions else None,
        "reportedCostUsd": math.fsum(costs) if costs else None,
        "requestsWithUnknownCost": reserved - len(costs) if known_count else None,
        "requestsWithUnknownPromptTokens": reserved - len(prompts) if known_count else None,
        "requestsWithUnknownCompletionTokens": reserved - len(completions) if known_count else None,
        "billingVerified": False,
        "attempts": items,
    }
