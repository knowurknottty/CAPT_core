"""Vessel Charter v3: distinct personas, per-vessel reasons, merit (non-patterned) selection."""
import pytest

from capt_runtime.cohort_contract import (
    CHARTER_FIELDS_V3, compile_cohort_objective, normalize_cohort_spec,
)
from capt_runtime.vessel_charter import selection_pattern, validate_vessel_text

N = 8          # vessels
CANDS = N * 3  # default candidateMultiplier
MERIT = [2, 3, 7, 11, 13, 17, 19, 23]   # not an arithmetic sequence
PERSONAS = [
    "clinical trial statistician", "adversarial red team engineer", "release manager",
    "sealed benchmark curator", "economist of compute budgets", "flaky test archaeologist",
    "philosopher of induction", "site reliability operator",
]
LENSES = [
    "false discovery control", "memoriser exploits", "rollback cost", "holdout leakage",
    "sealed case burn price", "flake versus fix separation", "generalisation warrant", "incident blast radius",
]


def spec(**policy):
    base = {"schemaVersion": "3.0.0"}
    base.update(policy)
    return {"cohortId": "R4", "vesselsPerCohort": N, "vesselCharterPolicy": base}


def ledger(sources=MERIT, personas=PERSONAS, reasons=None, why=None, lenses=LENSES):
    rows = []
    for c in range(1, CANDS + 1):
        rows.append(f"CAPT_CANDIDATE C{c:04d} | AXIS=axis{c}q | MECH=mech{c}q | FALSIFIER=fals{c}q | DELTA=delta{c}q")
    rows.append(f"CAPT_CHARTER_AUDIT | candidates={CANDS} | selected={N} | expansion_rounds=0")
    for i in range(N):
        tag = f"t{i}z"
        reason = (reasons or [f"chosen{i} because{i} {tag}r unique{i}"] * N)[i]
        fields = {
            "SOURCE": f"C{sources[i]:04d}", "WHO": f"who{tag}", "WHAT": f"what{tag}",
            "WHY": (why[i] if why else f"why{tag}"), "HOW": f"how{tag}",
            "AGAINST": f"against{tag}", "BIAS": f"bias{tag}", "EVIDENCE": f"evidence{tag}",
            "INTERACTIONS": f"inter{tag}", "FALSIFIER": f"fals{tag}", "DELTA": f"delta{tag}",
            "PERSONA": personas[i], "LENS": lenses[i], "SELECTED_BECAUSE": reason,
        }
        rows.append(f"CAPT_VESSEL R4-v{i + 1:04d} | " + " | ".join(f"{k}={v}" for k, v in fields.items()))
    return "\n".join(rows)


def test_policy_v3_normalizes_and_v2_default_unchanged():
    norm = normalize_cohort_spec(spec())["vesselCharterPolicy"]
    assert norm["schemaVersion"] == "3.0.0"
    assert norm["requiredFields"] == list(CHARTER_FIELDS_V3)
    assert norm["rejectPatternedSelection"] is True
    v2 = normalize_cohort_spec({"cohortId": "X", "vesselsPerCohort": 4, "vesselCharterPolicy": {"schemaVersion": "2.0.0"}})
    assert v2["vesselCharterPolicy"]["schemaVersion"] == "2.0.0"
    assert "PERSONA" not in v2["vesselCharterPolicy"]["requiredFields"]


@pytest.mark.parametrize("policy,code", [
    ({"personaPlan": PERSONAS[:3]}, "VESSEL_CHARTER_V3_PERSONA_PLAN_COUNT"),
    ({"personaPlan": [PERSONAS[0]] * N}, "VESSEL_CHARTER_V3_PERSONA_PLAN_INVALID_DUPLICATE"),
    ({"problemTerms": []}, "VESSEL_CHARTER_V3_PROBLEM_TERMS_INVALID"),
    ({"personaMaxSimilarity": 0.95}, "VESSEL_CHARTER_V3_SIMILARITY_RANGE"),
    ({"rejectPatternedSelection": False}, "VESSEL_CHARTER_V3_PATTERN_CHECK_REQUIRED"),
])
def test_policy_v3_rejects_bad_fields(policy, code):
    with pytest.raises(ValueError, match=code):
        normalize_cohort_spec(spec(**policy))


def test_valid_v3_ledger_passes():
    result = validate_vessel_text(ledger(), spec())
    assert result["valid"], result
    assert result["schemaVersion"] == "3.0.0"
    assert result["patternedSelection"] is None


@pytest.mark.parametrize("sources,kind", [
    (list(range(1, N + 1)), "prefix"),
    (list(range(5, N + 5)), "contiguous_block"),
    (list(range(1, 3 * N, 3)), "fixed_stride"),
])
def test_patterned_selection_rejected(sources, kind):
    result = validate_vessel_text(ledger(sources=sources), spec())
    assert not result["valid"]
    assert result["patternedSelection"]["kind"] == kind
    assert result["selectionEvidence"]["status"] == "patterned_selection_rejected"


def test_small_cohort_pattern_reported_not_enforced():
    assert selection_pattern([1, 2, 3]) == {"kind": "prefix", "start": 1, "stride": 1, "count": 3}
    assert selection_pattern([2, 3, 7]) is None
    assert selection_pattern([1, 1, 2]) is None


def test_near_duplicate_personas_rejected():
    personas = list(PERSONAS)
    personas[1] = personas[0]
    result = validate_vessel_text(ledger(personas=personas), spec())
    assert not result["valid"] and result["personaNearDuplicatePairs"]


def test_near_duplicate_lenses_rejected():
    lenses = list(LENSES)
    lenses[3] = lenses[2]
    result = validate_vessel_text(ledger(lenses=lenses), spec())
    assert not result["valid"] and result["lensNearDuplicatePairs"]


def test_copied_selection_reasons_rejected():
    same = ["strongest falsifier coverage of sealed burn tradeoff"] * N
    result = validate_vessel_text(ledger(reasons=same), spec())
    assert not result["valid"] and result["reasonNearDuplicatePairs"]


def test_persona_plan_enforced():
    assert validate_vessel_text(ledger(), spec(personaPlan=PERSONAS))["valid"]
    plan = list(PERSONAS)
    plan[2] = "tax accountant"
    result = validate_vessel_text(ledger(), spec(personaPlan=plan))
    assert not result["valid"] and result["personaPlanMismatches"] == ["R4-v0003"]


def test_problem_terms_enforced():
    terms = ["sealed", "memoriser", "flake", "holdout", "rollback", "budget", "induction", "incident", "discovery"]
    assert validate_vessel_text(ledger(), spec(problemTerms=terms))["valid"]
    result = validate_vessel_text(ledger(), spec(problemTerms=["sealed"]))
    assert not result["valid"]
    assert "R4-v0001" in result["problemUnrelatedVessels"]


def test_missing_v3_field_invalid():
    text = ledger().replace("| SELECTED_BECAUSE=", "| NOTE=", 1)
    result = validate_vessel_text(text, spec())
    assert not result["valid"] and result["missingFields"]


def test_contract_text_carries_v3_rules_and_plan():
    text = compile_cohort_objective("Design a promotion rule.", provider="openrouter", model="m",
                                    cohort_spec=spec(personaPlan=PERSONAS, problemTerms=["sealed"]))
    assert "Vessel Charter contract v3 additions" in text
    assert "R4-v0003: release manager" in text
    assert "arithmetic sequence" in text and "SELECTED_BECAUSE" in text


def test_frozen_prepared_spec_renormalizes_like_the_approved_spec(tmp_path):
    """Regression: approved runs freeze lists to tuples, and post-run validation
    re-normalized that frozen spec, raising VESSEL_CHARTER_V3_PERSONA_PLAN_INVALID
    after a successful provider call and leaving the task open."""
    from capt_runtime.prepared_execution import freeze
    from capt_runtime.vessel_charter import validate_vessel_artifact
    approved = normalize_cohort_spec(spec(personaPlan=PERSONAS, problemTerms=["sealed", "holdout"]))
    frozen = freeze({"cohortSpec": approved})["cohortSpec"]
    assert isinstance(frozen["vesselCharterPolicy"]["personaPlan"], tuple)
    assert normalize_cohort_spec(dict(frozen)) == approved
    artifact = tmp_path / "ledger.md"
    artifact.write_text(ledger())
    from_frozen = validate_vessel_artifact(artifact, dict(frozen))
    from_approved = validate_vessel_artifact(artifact, approved)
    assert from_frozen == from_approved
    assert from_frozen["required"] is True
