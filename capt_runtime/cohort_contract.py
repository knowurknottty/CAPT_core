"""Typed cohort execution contract shared by approval and dispatch."""
from __future__ import annotations

from typing import Any, Dict, Optional

MAX_COHORTS = 24
MAX_VESSELS_PER_COHORT = 1000
OUTPUT_MODALITIES = frozenset({"text", "image"})
IMAGE_OUTPUT_FORMATS = frozenset({"png", "jpeg", "webp"})

LEGACY_CHARTER_FIELDS = (
    "WHO", "WHAT", "WHY", "HOW", "AGAINST",
    "BIAS", "EVIDENCE", "INTERACTIONS", "FALSIFIER", "DELTA",
)
CHARTER_FIELDS_V2 = (
    "SOURCE", "WHO", "WHAT", "WHY", "HOW", "AGAINST",
    "BIAS", "EVIDENCE", "INTERACTIONS", "FALSIFIER", "DELTA",
)
CANDIDATE_FIELDS_V2 = ("AXIS", "MECH", "FALSIFIER", "DELTA")
# v3 adds who each vessel is (PERSONA), the angle it brings to this problem (LENS),
# and a per-vessel reason it was selected over the other candidates.
CHARTER_FIELDS_V3 = CHARTER_FIELDS_V2 + ("PERSONA", "LENS", "SELECTED_BECAUSE")
V3_PERSONA_MAX_SIMILARITY = 0.5
V3_REASON_MAX_SIMILARITY = 0.6
_V3_SIMILARITY_RANGE = (0.2, 0.9)


def default_charter_policy(vessels: int) -> Dict[str, Any]:
    """Return the current strict deep-charter policy for text cohort runs."""
    return {
        "schemaVersion": "2.0.0",
        "mode": "deep_charters",
        "candidateMultiplier": 3,
        "coreVessels": min(int(vessels), 22),
        "adaptiveExpansion": max(0, int(vessels) - 22),
        "recursiveExpansion": True,
        "strictLedger": True,
        "candidateManifest": True,
        "candidateMaxWords": 48,
        "candidateRequiredFields": list(CANDIDATE_FIELDS_V2),
        "requiredFields": list(CHARTER_FIELDS_V2),
    }


def _legacy_charter_policy(value: Dict[str, Any], vessels: int) -> Dict[str, Any]:
    """Normalize pre-v2 policies without retroactively strengthening receipts."""
    multiplier = value.get("candidateMultiplier", 3)
    if isinstance(multiplier, bool) or not isinstance(multiplier, int):
        raise ValueError("VESSEL_CHARTER_MULTIPLIER_INVALID")
    if not 2 <= multiplier <= 8:
        raise ValueError("VESSEL_CHARTER_MULTIPLIER_RANGE")
    fields = value.get("requiredFields") or list(LEGACY_CHARTER_FIELDS)
    return {
        "schemaVersion": "1.0.0",
        "mode": "deep_charters",
        "candidateMultiplier": multiplier,
        "coreVessels": min(int(vessels), 22),
        "adaptiveExpansion": max(0, int(vessels) - 22),
        "recursiveExpansion": True,
        "strictLedger": True,
        "candidateManifest": False,
        "requiredFields": [str(x).upper() for x in fields],
    }


def normalize_charter_policy(value: Any, vessels: int) -> Dict[str, Any]:
    if value is None:
        return default_charter_policy(vessels)
    if not isinstance(value, dict):
        raise ValueError("VESSEL_CHARTER_POLICY_MUST_BE_OBJECT")

    version = str(value.get("schemaVersion") or "1.0.0").strip()
    if version in {"1", "1.0", "1.0.0"}:
        return _legacy_charter_policy(value, vessels)
    if version not in ("2.0.0", "3.0.0"):
        raise ValueError("VESSEL_CHARTER_POLICY_SCHEMA_INVALID")

    policy = default_charter_policy(vessels)
    mode = str(value.get("mode") or policy["mode"]).strip()
    if mode != "deep_charters":
        raise ValueError("VESSEL_CHARTER_POLICY_MODE_INVALID")
    multiplier = value.get("candidateMultiplier", policy["candidateMultiplier"])
    if isinstance(multiplier, bool) or not isinstance(multiplier, int):
        raise ValueError("VESSEL_CHARTER_MULTIPLIER_INVALID")
    if not 2 <= multiplier <= 8:
        raise ValueError("VESSEL_CHARTER_MULTIPLIER_RANGE")
    max_words = value.get("candidateMaxWords", policy["candidateMaxWords"])
    if isinstance(max_words, bool) or not isinstance(max_words, int):
        raise ValueError("VESSEL_CHARTER_CANDIDATE_WORD_LIMIT_INVALID")
    if not 16 <= max_words <= 96:
        raise ValueError("VESSEL_CHARTER_CANDIDATE_WORD_LIMIT_RANGE")
    policy["candidateMultiplier"] = multiplier
    policy["candidateMaxWords"] = max_words
    if version == "3.0.0":
        policy.update(_normalize_v3_fields(value, vessels))
    return policy


def _normalize_text_list(
    raw: Any, *, code: str, min_len: int, max_len: int, max_items: int
) -> list[str]:
    # Approved executions are frozen before admission (lists become tuples), and
    # the post-run validator re-normalizes that frozen spec: accept both shapes.
    if not isinstance(raw, (list, tuple)) or not raw or len(raw) > max_items:
        raise ValueError(code)
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError(code)
        text = " ".join(item.split())
        if not min_len <= len(text) <= max_len:
            raise ValueError(code)
        key = text.lower()
        if key in seen:
            raise ValueError(code + "_DUPLICATE")
        seen.add(key)
        out.append(text)
    return out


def _normalize_similarity(value: Dict[str, Any], key: str, default: float) -> float:
    raw = value.get(key, default)
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise ValueError("VESSEL_CHARTER_V3_SIMILARITY_INVALID")
    low, high = _V3_SIMILARITY_RANGE
    if not low <= float(raw) <= high:
        raise ValueError("VESSEL_CHARTER_V3_SIMILARITY_RANGE")
    return float(raw)


def _normalize_v3_fields(value: Dict[str, Any], vessels: int) -> Dict[str, Any]:
    """v3 policy additions. personaPlan and problemTerms are optional; when given
    they become part of the immutable approval binding like every other field."""
    extra: Dict[str, Any] = {
        "schemaVersion": "3.0.0",
        "requiredFields": list(CHARTER_FIELDS_V3),
        "personaMaxSimilarity": _normalize_similarity(
            value, "personaMaxSimilarity", V3_PERSONA_MAX_SIMILARITY
        ),
        "reasonMaxSimilarity": _normalize_similarity(
            value, "reasonMaxSimilarity", V3_REASON_MAX_SIMILARITY
        ),
        "rejectPatternedSelection": True,
    }
    if value.get("rejectPatternedSelection", True) is not True:
        raise ValueError("VESSEL_CHARTER_V3_PATTERN_CHECK_REQUIRED")
    if value.get("personaPlan") is not None:
        plan = _normalize_text_list(
            value["personaPlan"], code="VESSEL_CHARTER_V3_PERSONA_PLAN_INVALID",
            min_len=3, max_len=120, max_items=MAX_VESSELS_PER_COHORT,
        )
        if len(plan) != int(vessels):
            raise ValueError("VESSEL_CHARTER_V3_PERSONA_PLAN_COUNT")
        extra["personaPlan"] = plan
    if value.get("problemTerms") is not None:
        extra["problemTerms"] = _normalize_text_list(
            value["problemTerms"], code="VESSEL_CHARTER_V3_PROBLEM_TERMS_INVALID",
            min_len=3, max_len=40, max_items=32,
        )
    return extra


def normalize_cohort_spec(value: Any) -> Optional[Dict[str, Any]]:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise ValueError("COHORT_SPEC_MUST_BE_OBJECT")
    cohort_id = str(value.get("cohortId") or "").strip()
    if not cohort_id:
        raise ValueError("COHORT_ID_REQUIRED")
    vessels = value.get("vesselsPerCohort")
    if isinstance(vessels, bool) or not isinstance(vessels, int):
        raise ValueError("COHORT_VESSEL_COUNT_INVALID")
    if not 1 <= vessels <= MAX_VESSELS_PER_COHORT:
        raise ValueError("COHORT_VESSEL_COUNT_RANGE")
    configuration_id = str(value.get("configurationId") or "default").strip()
    if not configuration_id:
        raise ValueError("COHORT_CONFIGURATION_ID_REQUIRED")

    normalized: Dict[str, Any] = {
        "cohortId": cohort_id,
        "vesselsPerCohort": vessels,
        "configurationId": configuration_id,
    }
    output_modality = "text"
    if "outputModality" in value or "outputFormat" in value:
        output_modality = str(value.get("outputModality") or "text").strip().lower()
        if output_modality not in OUTPUT_MODALITIES:
            raise ValueError("COHORT_OUTPUT_MODALITY_INVALID")
        normalized["outputModality"] = output_modality
        raw_format = str(value.get("outputFormat") or "").strip().lower()
        if output_modality == "image":
            output_format = raw_format or "png"
            if output_format not in IMAGE_OUTPUT_FORMATS:
                raise ValueError("COHORT_IMAGE_OUTPUT_FORMAT_INVALID")
            normalized["outputFormat"] = output_format
        elif raw_format:
            raise ValueError("COHORT_TEXT_OUTPUT_FORMAT_FORBIDDEN")

    # The deep Vessel Charter is a textual result contract. Preserve and normalize
    # it for text cohorts, but do not bind a text ledger to a binary image artifact.
    if output_modality == "text" and "vesselCharterPolicy" in value:
        normalized["vesselCharterPolicy"] = normalize_charter_policy(
            value.get("vesselCharterPolicy"), vessels
        )
    # One approved cohort is not permission for unlimited provider round-trips.
    # Strict charter councils default to ONE physical inference even if a
    # read-only ToolBridge is otherwise authorized. Explicit higher limits must
    # participate in the immutable HumanApproval cohort binding.
    if "maxPhysicalProviderRequests" in value or (
        isinstance(normalized.get("vesselCharterPolicy"), dict)
        and normalized["vesselCharterPolicy"].get("strictLedger")
    ):
        limit = value.get("maxPhysicalProviderRequests", 1)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 24:
            raise ValueError("COHORT_PHYSICAL_PROVIDER_REQUEST_LIMIT_INVALID")
        normalized["maxPhysicalProviderRequests"] = limit
    return normalized


def _charter_contract(spec: Dict[str, Any]) -> str:
    policy = spec.get("vesselCharterPolicy")
    if policy is None:
        return ""
    count = int(spec["vesselsPerCohort"])
    cohort_id = str(spec["cohortId"])
    candidate_count = count * int(policy["candidateMultiplier"])
    fields = " | ".join(f"{name}=<...>" for name in policy["requiredFields"])

    if not policy.get("candidateManifest"):
        return (
            "\nCAPT deep Vessel Charter contract (legacy v1):\n"
            f"- requested_vessels: {count}; this is a design target, not a filler quota;\n"
            f"- generate at least {candidate_count} candidate deep charters before selection;\n"
            f"- select exactly {count} non-redundant vessels whenever substantively possible;\n"
            f"- persist: CAPT_CHARTER_AUDIT | generated={candidate_count} | selected={count} | "
            "deduplicated=<integer> | expansion_rounds=<integer>\n"
            f"- persist one row per vessel: CAPT_VESSEL {cohort_id}-vNNNN | {fields}\n"
        )

    candidate_fields = " | ".join(
        f"{name}=<...>" for name in policy["candidateRequiredFields"]
    )
    return (
        "\nCAPT deep Vessel Charter contract v2:\n"
        f"- requested_vessels: {count}; this is a design target, not a filler quota;\n"
        f"- produce a physically countable DEDUPLICATED candidate manifold of at least "
        f"{candidate_count} surviving candidate charters before selection;\n"
        f"- core_vessels: {policy['coreVessels']}; adaptive_challenge_vessels: "
        f"{policy['adaptiveExpansion']};\n"
        "- recursively expand shallow/redundant areas with adversarial twins, interaction "
        "specialists, unresolved-evidence specialists, implementation rivals, assumption "
        "challengers, counterexample constructors, and alternative paradigms;\n"
        "- candidate identity is causal, not cosmetic: distinguish causal question, "
        "mechanism, falsifier, and decision consequence;\n"
        f"- persist every surviving candidate compactly (<= {policy['candidateMaxWords']} "
        "words across field values) using exactly:\n"
        f"  CAPT_CANDIDATE C0001 | {candidate_fields}\n"
        "- candidate IDs must use canonical C + four digits (C0001, C0002, ...); never use CN0001. IDs must be unique and sequentially countable; CAPT independently "
        "checks count and near-duplicate signatures;\n"
        f"- select exactly {count} non-redundant vessels whenever substantively possible; "
        "never silently lower the requested count and never invent filler;\n"
        "- each selected vessel must reference its originating candidate with SOURCE=C0001-style canonical IDs; "
        "one source candidate may feed at most one selected vessel;\n"
        "- persist exactly one audit row AFTER the candidate manifest and before vessels:\n"
        f"  CAPT_CHARTER_AUDIT | candidates=<physical_candidate_row_count> | selected={count} | "
        "expansion_rounds=<integer>\n"
        f"- candidates in the audit must equal the actual physical candidate-row count and be at least {candidate_count};\n"
        "- CAPT validates candidates=physical candidate-row count and selected=physical "
        "vessel-row count; self-reported counts cannot substitute for missing rows;\n"
        "- persist one selected row per vessel using exactly:\n"
        f"  CAPT_VESSEL {cohort_id}-vNNNN | {fields}\n"
        "- every required field must be non-empty; selected charter orthogonality is "
        "independently checked;\n"
        "- keep selected rows compact (target <= 140 words each) and post-ledger synthesis "
        "bounded (target <= 1500 words);\n"
        "- CAPT, not the model, owns staging-artifact persistence. Do not claim persistence "
        "is incomplete merely because model filesystem writes are prohibited;\n"
        "- if the analytical cohort itself cannot satisfy the contract, emit the exact line "
        "CAPT_COHORT_INCOMPLETE and explain why; otherwise do not use that marker;\n"
        "- after the ledger, synthesize consensus, dissent, interactions, weak spots, "
        "vessel utility, and next falsifiable experiments.\n"
    ) + _charter_contract_v3(spec, policy)


def _charter_contract_v3(spec: Dict[str, Any], policy: Dict[str, Any]) -> str:
    if str(policy.get("schemaVersion")) != "3.0.0":
        return ""
    cohort_id = str(spec["cohortId"])
    lines = [
        "\nCAPT deep Vessel Charter contract v3 additions:\n",
        "- every vessel is a distinct persona (PERSONA: who it is, e.g. a discipline, role or "
        "stakeholder) with a distinct LENS (the angle it brings to THIS problem); personas "
        "must differ from each other yet each must bear directly on the problem;\n",
        "- SELECTED_BECAUSE states, in that vessel's own words, why its source candidate was "
        "chosen over the others; reasons must not be copied between vessels;\n",
        f"- CAPT rejects near-duplicate personas (similarity > {policy['personaMaxSimilarity']}) "
        f"and near-duplicate reasons (similarity > {policy['reasonMaxSimilarity']});\n",
        "- select on merit: CAPT rejects any selection whose SOURCE ids form an arithmetic "
        "sequence (for example C0001..C0022, a contiguous block, or every k-th candidate);\n",
    ]
    plan = policy.get("personaPlan")
    if plan:
        lines.append("- assigned personas (PERSONA must equal the assignment exactly):\n")
        lines.extend(
            f"  {cohort_id}-v{i:04d}: {persona}\n" for i, persona in enumerate(plan, 1)
        )
    terms = policy.get("problemTerms")
    if terms:
        lines.append(
            "- each vessel's PERSONA, LENS, WHY or HOW must name at least one problem term: "
            + "; ".join(terms) + "\n"
        )
    return "".join(lines)


def compile_cohort_objective(
    objective: str,
    *,
    provider: str,
    model: str,
    cohort_spec: Optional[Dict[str, Any]],
) -> str:
    base = str(objective or "").strip()
    if not base:
        raise ValueError("COHORT_OBJECTIVE_REQUIRED")
    spec = normalize_cohort_spec(cohort_spec)
    if spec is None:
        return base
    count = int(spec["vesselsPerCohort"])
    cohort_id = str(spec["cohortId"])
    first = f"{cohort_id}-v0001"
    last = f"{cohort_id}-v{count:04d}"
    modality = str(spec.get("outputModality") or "text")
    policy = spec.get("vesselCharterPolicy")
    if modality == "text" and isinstance(policy, dict) and policy.get("strictLedger"):
        from .source_fidelity import source_coverage_contract
        source_contract = source_coverage_contract(base)
        candidate_count = count * int(policy["candidateMultiplier"])
        # Strict cohorts must preserve the mandatory audit evidence even if a
        # lengthy user objective consumes the model's finite output window.
        # This changes only FUTURE prompt bindings; never revise a frozen
        # approval or previously submitted provider request.
        base = (
            "CAPT STRICT OUTPUT ORDER (MANDATORY; BEFORE ANY REPORT PROSE):\n"
            f"1. Emit at least {candidate_count} unique, complete CAPT_CANDIDATE rows.\n"
            "2. Emit the single CAPT_CHARTER_AUDIT row for the physical candidates.\n"
            f"3. Emit exactly {count} complete CAPT_VESSEL rows with unique SOURCE ids.\n"
            "4. ONLY THEN write the requested review, findings, dispositions and "
            "synthesis. These do not replace the mandatory ledger.\n"
            "If output or context limits prevent completing the physical ledger, "
            "write CAPT_COHORT_INCOMPLETE and disclose the missing rows instead "
            "of claiming completion. No partial report is certified.\n\n"
            + base + source_contract
        )
    common = (
        base
        + "\n\nCAPT native cohort execution contract:\n"
        + f"- cohort_id: {cohort_id}\n"
        + f"- provider_id: {provider}\n"
        + f"- model_id: {model}\n"
        + f"- configuration_id: {spec['configurationId']}\n"
        + f"- output_modality: {modality}\n"
        + f"- logical_vessels: {count}\n"
        + f"- vessel_namespace: {first}..{last}\n"
        + (
            f"- approved_max_physical_provider_requests: {spec['maxPhysicalProviderRequests']}\n"
            if "maxPhysicalProviderRequests" in spec else ""
        )
        + "- this is ONE provider inference for the whole cohort; never fan "
          "logical vessels out into separate provider calls;\n"
    )
    if modality == "image":
        return (
            common
            + f"- interpret exactly {count} logical vessels as distinct visual design "
              "lenses with non-redundant constraints;\n"
            + "- reconcile those lenses inside this single inference into ONE final "
              "visual artifact; do not emit a textual cohort report instead;\n"
            + "- preserve useful tension between lenses through composition, hierarchy, "
              "symbolism, typography, information density, and negative space;\n"
            + "- the final image is unverified provider output until CAPT records and a "
              "human accepts its verification claim.\n"
        )
    return (
        common
        + f"- instantiate exactly {count} distinct internal analytical "
          "perspectives with non-redundant axes;\n"
        + "- preserve dissent, uncertainty, and counterevidence before convergence;\n"
        + _charter_contract(spec)
        + "- end with a cohort synthesis covering consensus, dissent, weak spots, "
          "and next experiments.\n"
    )
