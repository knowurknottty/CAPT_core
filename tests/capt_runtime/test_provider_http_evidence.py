"""R10-v4 evidence witnesses, no socket, provider credential or runtime grant."""
from dataclasses import asdict
import json

import pytest

from capt_runtime import provider_http_evidence as http
from capt_runtime.manifest_execution_contract import ManifestDenied, digest

NOW = 1000
GEN = "gen-fixture-abc"
ABSENT = object()


def body(kind=ABSENT, **extra):
    error = {"code": 429, "message": "Fixture refusal"}
    if kind is not ABSENT:
        error["metadata"] = {"error_type": kind}
    return json.dumps({"error": error, **extra}).encode()


def error(status=502, kind=ABSENT, *, raw=None, observed=NOW + 1,
          complete=True, output=False, gen=GEN):
    head = http.capture_head(status, [("X-Generation-Id", gen)] if gen else [], NOW)
    return http.observe_error(head, body(kind) if raw is None else raw,
                              observed_epoch=observed, body_complete=complete,
                              output_observed=output)


def record(**fields):
    data = {
        "id": GEN, "native_tokens_prompt": 0, "native_tokens_completion": 0,
        "native_tokens_reasoning": 0, "tokens_completion": 0, "total_cost": 0,
    }
    data.update(fields)
    return json.dumps({"data": data}).encode()


@pytest.mark.parametrize("status", [401, 402, 429, 503])
def test_no_type_actual_status_allowlist(status):
    s = error(status, gen=None)
    assert s.ending == "reissue_exhausted" and s.cost_units == 0
    assert not s.waiting_for_record and not s.connection_open


@pytest.mark.parametrize("kind", [
    "authentication", "permission_denied", "payment_required",
    "rate_limit_exceeded", "provider_overloaded", "not_found",
    "invalid_request", "invalid_prompt", "string_too_long", "payload_too_large",
])
def test_typed_refusal_allowlist(kind):
    s = error(403, kind)
    assert s.ending == "reissue_exhausted" and s.error_type == kind
    assert s.error_digest == digest(body(kind))


@pytest.mark.parametrize("status,kind", [
    (400, ABSENT), (403, ABSENT), (408, ABSENT), (502, ABSENT),
    (400, "context_length_exceeded"), (400, "max_tokens_exceeded"),
    (403, "refusal"), (403, "content_policy_violation"),
    (429, "new_error_unknown"), (429, None), (429, {}),
    (200, "authentication"), (200, ABSENT), (302, "invalid_request"),
])
def test_unproven_refusal_waits_even_if_body_code_is_429(status, kind):
    s = error(status, kind)
    assert s.waiting_for_record and s.cost_units is None
    assert not s.connection_open
    s = http.expire_wait(s, now=s.cutoff_epoch)
    assert s.ending == "indeterminate" and s.cost_units is None


@pytest.mark.parametrize("extra", [
    {"usage": {"completion_tokens": 1}}, {"usage": {"completion_tokens": 0}},
    {"choices": [{"finish_reason": "stop"}]}, {"tokens": 1},
    {"generation_started": True}, {"error_type": "refusal"},
])
def test_extra_body_fields_never_prove_zero(extra):
    assert error(429, raw=body(**extra)).waiting_for_record


@pytest.mark.parametrize("raw", [
    b'{"error":{"code":429,"message":"generation started"}}',
    b'{"error":{"code":429,"message":"generation stopped"}}',
    b'{"error":{"code":429,"message":"generated 3 tokens"}}',
    b'{"error":{"code":429,"message":"no","metadata":{"raw":{"tokens":10}}}}',
    b'{"error":{"code":429,"message":"no","metadata":null}}',
    b'{"error":{"code":429,"message":"no","metadata":{"error_type":null}}}',
    b'{"error":{"code":429,"message":"no","metadata":{"error_type":"refusal","error_type":"authentication"}}}',
    b'{"error":{"code":429,"message":"no","metadata":{"error_type":NaN}}}',
    b'{"error":', b'', b'<html>429</html>',
])
def test_contradiction_malformed_or_unknown_structure_keeps_hold(raw):
    s = error(429, raw=raw)
    assert s.ending is None and s.cost_units is None


def test_non_complete_body_and_observed_content_deny_zero():
    assert error(401, complete=False).ending is None
    assert error(401, output=True).ending is None
    # Even a stream's explicit all-zero usage cannot produce pre-stream proof.
    assert error(200, raw=body("authentication", usage={"completion_tokens": 0})).ending is None


def test_head_generation_identity_and_no_duplicate_collapse():
    h = http.capture_head(200, [("x-GeNeRaTiOn-iD", " " + GEN + "\t"),
                                ("Content-Type", "text/event-stream")], NOW)
    assert h.generation_id == GEN and h.content_type == "text/event-stream"
    assert http.observe_error(h, body(), observed_epoch=NOW + 2,
                              body_complete=True, output_observed=False).generation_id == GEN
    with pytest.raises(ManifestDenied, match="HTTP_HEADER_DUPLICATE"):
        http.capture_head(200, [("X-Generation-Id", GEN), ("x-generation-id", GEN)], NOW)
    with pytest.raises(ManifestDenied, match="HTTP_GENERATION_CONFLICT"):
        http.observe_error(h, body(), observed_epoch=NOW + 2, body_complete=True,
                           output_observed=False, stream_generation_id="gen-other")


@pytest.mark.parametrize("headers", [
    [("X-Generation-Id", "gen-bad/id")],
    [("X-Bad", "ok\r\nX-Generation-Id: gen-other")],
    [("X-Bad", "a" * 65536)],
    [("X-Bad", "")] * 101,
])
def test_header_bounds(headers):
    with pytest.raises(ManifestDenied):
        http.capture_head(200, headers, NOW)


def test_stop_scope_uses_type_or_real_status_not_internal_code():
    assert error(401).stop_scope == "key_refusal"
    assert error(402).stop_scope == "balance_refusal"
    assert error(403, "permission_denied").stop_scope == "request_refusal"
    assert error(403, "refusal").stop_scope is None
    assert error(403, "content_policy_violation").stop_scope is None
    assert error(200, "authentication").stop_scope == "key_refusal"
    assert error(200).stop_scope is None


def test_record_zero_before_cutoff_and_expiry_cannot_override_error():
    s = error(502)
    assert s.error_epoch == NOW and s.cutoff_epoch == NOW + 600
    # No grant/deadline state enters the wait reducer.
    s = http.observe_record(s, 200, record(native_tokens_prompt=15), now=NOW + 599)
    assert s.ending == "reissue_exhausted" and s.ending_reason == "record_zero"
    assert s.cost_units == 0 and s.native_prompt == 15
    assert http.expire_wait(s, now=NOW + 900).ending == s.ending


@pytest.mark.parametrize("field", ["native_tokens_completion", "native_tokens_reasoning",
                                  "tokens_completion", "total_cost"])
def test_null_never_proves_zero(field):
    s = http.observe_record(error(), 200, record(**{field: None}), now=NOW + 30)
    assert s.ending is None
    s = http.expire_wait(s, now=NOW + 600)
    assert s.ending == "indeterminate"


@pytest.mark.parametrize("field", ["native_tokens_completion", "native_tokens_reasoning",
                                  "tokens_completion", "total_cost"])
def test_positive_evidence_is_not_retryable(field):
    s = http.observe_record(error(403, "refusal"), 200, record(**{field: 1}), now=NOW + 30)
    assert s.ending == "failed" and s.ending_reason == "record_positive"


def test_a_positive_subunit_cost_is_never_zero():
    raw = record().replace(b'"total_cost": 0', b'"total_cost": 0.00000000000000001')
    parsed = http.parse_record(200, raw, GEN)
    assert parsed.cost_units == 1 and not parsed.cost_exact_zero
    assert http.observe_record(error(), 200, raw, now=NOW + 20).ending == "failed"


@pytest.mark.parametrize("when", [NOW + 600, NOW + 601, NOW + 86400])
def test_late_record_changes_cost_only_even_after_restart(when):
    s = error()
    # A reconstructed state first expires the durable cutoff, even without a
    # separate timeout tick at the boundary.
    s = http.observe_record(s, 200, record(total_cost=0.01), now=when)
    assert s.ending == "indeterminate" and s.ending_reason == "record_wait_expired"
    assert s.cost_units == 100000000


def test_late_zero_never_rewrites_indeterminate():
    s = http.expire_wait(error(), now=NOW + 600)
    s = http.observe_record(s, 200, record(), now=NOW + 1000)
    assert s.ending == "indeterminate" and s.cost_units == 0


def test_slow_error_body_cannot_rebase_cutoff():
    s = error(429, observed=NOW + 600)
    assert s.ending == "indeterminate" and s.error_epoch == NOW
    # For an SSE response, the error event, rather than the HTTP 200 head,
    # begins the record wait.
    s = error(200, observed=NOW + 30)
    assert s.error_epoch == NOW + 30 and s.cutoff_epoch == NOW + 630


@pytest.mark.parametrize("raw,status", [(record(id="gen-other"), 200), (record(), 404),
                                        (record(native_tokens_reasoning=True), 200),
                                        (record(total_cost=-1), 200),
                                        (b'{"data":{"id":"gen-fixture-abc","id":"gen-other"}}', 200)])
def test_wrong_or_malformed_record_not_evidence(raw, status):
    s = error()
    with pytest.raises(ManifestDenied):
        http.observe_record(s, status, raw, now=NOW + 20)
    assert s.ending is None and s.cost_units is None


def test_observed_output_conflicts_with_zero_record():
    s = error(output=True)
    s = http.observe_record(s, 200, record(), now=NOW + 20)
    assert s.record_conflict and s.ending is None
    assert http.expire_wait(s, now=NOW + 600).ending == "indeterminate"


def test_conflicting_late_record_does_not_lower_cost_or_replace_ending():
    s = http.observe_record(error(), 200, record(native_tokens_completion=7, total_cost=0.01), now=NOW + 20)
    t = http.observe_record(s, 200, record(), now=NOW + 30)
    assert t.record_conflict and t.ending == s.ending == "failed"
    assert t.cost_units == s.cost_units and t.native_completion == 7
    assert t.record_output_positive


def test_no_id_no_lookup_and_no_clock_rollback():
    s = error(gen=None)
    with pytest.raises(ManifestDenied, match="HTTP_RECORD_NO_ID"):
        http.observe_record(s, 200, record(), now=NOW + 20)
    with pytest.raises(ManifestDenied):
        http.expire_wait(s, now=NOW)
    assert http.expire_wait(s, now=NOW + 600).ending == "indeterminate"


def test_pure_replay_matches_exact_transition_sequence():
    def replay():
        s = error()
        s = http.observe_record(s, 200, record(native_tokens_reasoning=None, total_cost=None), now=NOW + 20)
        s = http.expire_wait(s, now=NOW + 600)
        return http.observe_record(s, 200, record(total_cost=0.02), now=NOW + 601)
    assert asdict(replay()) == asdict(replay())


@pytest.mark.parametrize("field", ["native_tokens_completion_images", "num_media_completion"])
def test_explicit_null_media_count_does_not_prove_zero(field):
    assert not http.parse_record(200, record(**{field: None}), GEN).zero_proven
    assert http.parse_record(200, record(**{field: 1}), GEN).output_positive


def test_malformed_auth_or_balance_stops_unsent_without_zero_proof():
    for status, scope in [(401, "key_refusal"), (402, "balance_refusal")]:
        s = error(status, raw=b'{"broken":')
        assert s.stop_scope == scope and s.ending is None
        assert s.cost_units is None and not s.cost_settleable


def test_partial_record_cost_observation_is_not_yet_settleable():
    s = http.observe_record(error(), 200, record(native_tokens_reasoning=None), now=NOW + 20)
    assert s.cost_units == 0 and s.ending is None and not s.cost_settleable
    t = http.expire_wait(s, now=NOW + 600)
    assert t.ending == "indeterminate" and not t.cost_settleable
    t = http.observe_record(t, 200, record(), now=NOW + 601)
    assert t.ending == "indeterminate" and t.cost_settleable
    u = http.observe_record(t, 200, record(total_cost=1), now=NOW + 602)
    assert u.record_conflict and not u.cost_settleable and u.cost_units == 10000000000


def test_successful_record_unknown_not_native_equivalence():
    import json
    from capt_runtime.provider_http_evidence import successful_record
    raw=json.dumps({"data":{"id":"gen-fixture-001","native_tokens_prompt":17,
                            "native_tokens_completion":8,"native_tokens_reasoning":3}}).encode()
    evidence=successful_record(200,raw,"gen-fixture-001",
                              stream_usage={"prompt":17,"completion":8},stream_cost=0)
    assert evidence["comparisons"]=={"prompt":"unknown","completion":"unknown","cost":"unknown"}
    assert evidence["normalizedPrompt"] is None and evidence["costUnits"] is None
    assert evidence["nativePrompt"]==17 and evidence["nativeReasoning"]==3
