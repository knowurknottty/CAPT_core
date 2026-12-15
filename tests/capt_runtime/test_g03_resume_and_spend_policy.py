"""G03 (PR #272 at a67e8d32): failed-resume evidence and operator compiler spend policy.

Drives the production compiler wiring (``PolicyBoundPromptCompiler`` ->
``OpenAICompatiblePromptCompilerTransport``) through the supported
RuntimeCommandService entry points against a real on-disk EventStore that is
closed and reopened to model a daemon restart. HTTP is a local fake that
answers from a ``PassScript``: no model, no network, no spend. These tests
prove CAPT's accounting, persistence and authority behaviour, not output
quality.
"""
from __future__ import annotations

import json
import time
import urllib.error

import pytest

from capt_runtime.prompt_compiler import PromptCompileRequest
from capt_runtime.prompt_compiler.attempts import (
    accounting_for, failure_code, sanitize_failure, session_spend,
)
from capt_runtime.resource_governor import BudgetCeilingExceeded
from capt_runtime.services import RuntimeService
from capt_runtime.store import EventStore
from desktop.m1_command_service import RuntimeCommandService
from desktop.prompt_compiler_policy import (
    CompilerPolicyError, limits_for, validate_policy, main as policy_main,
)
from desktop.prompt_compiler_provider import (
    FailoverPromptCompiler, PromptCompilerSelection, _compiler_from_selection,
)
from tests.capt_runtime.pass_scripts import PassScript, finding, intent_passes, stage_output

pytestmark = pytest.mark.usefixtures("ephemeral_state_key")

SECRET = "SECRET-sk-live-0123456789"
PROVIDER, MODEL = "deepseek", "deepseek-chat"
# 1000 input + 500 output tokens per call at 0.5 / 1.5 USD per million.
PER_CALL_USD = round((1000 * 0.5 + 500 * 1.5) / 1_000_000, 10)
Q = "Which page should change?"


def _cmd(op, payload, cid):
    return {"commandId": cid, "operatorId": "operator", "sessionId": "session", "schemaVersion": "1.0.0",
            "correlationId": "corr-" + cid, "idempotencyKey": "idem-" + cid,
            "timestamp": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), "op": op, "payload": payload}


def _ok(receipt):
    assert receipt["status"] == "accepted", receipt
    return receipt["result"]


def _rejected(receipt, code):
    assert receipt["status"] == "rejected", receipt
    assert code in str(receipt.get("detail")), receipt
    return str(receipt.get("detail"))


def _ref(p):
    return {"proposalId": p["proposalId"], "proposalRevision": p["revision"]}


def _policy(ui, *, ceiling=0.05, requests=32, local=None):
    doc = {"schema": "capt.prompt-compiler-policy/1",
           "hosted": [{"provider": PROVIDER, "model": MODEL, "maxCostUsdPerSession": ceiling,
                       "maxRequestsPerSession": requests,
                       "inputUsdPerMillionTokens": 0.5, "outputUsdPerMillionTokens": 1.5}]}
    if local is not None:
        doc["local"] = local
    (ui / "prompt-compiler-policy.json").write_text(json.dumps(doc))


class FakeHTTP:
    """Answers chat-completions requests from a PassScript; injects failures by (stage, step, pass)."""

    def __init__(self, script, usage=True):
        self.script = script
        self.usage = usage
        self.fail = {}
        self.posts = []

    def __call__(self, request, timeout):
        body = json.loads(request.data.decode())
        payload = json.loads(body["messages"][1]["content"])
        self.posts.append((payload["stage"], payload.get("step", "draft"), payload.get("pass", 0)))
        action = self.fail.get(self.posts[-1])
        if action == "timeout":
            raise TimeoutError(SECRET + " upstream echoed the prompt")
        if action == "http500":
            raise urllib.error.HTTPError("https://api.example.invalid/v1?key=" + SECRET, 500, SECRET, {}, None)
        if action == "refused":
            raise urllib.error.URLError(ConnectionRefusedError(SECRET))
        envelope = {"choices": [{"finish_reason": "stop", "message": {"content": json.dumps(self.script(payload))}}]}
        if action == "null_message":
            envelope = {"choices": [{"finish_reason": "stop", "message": None}], "reply": SECRET}
        if self.usage:
            envelope["usage"] = {"prompt_tokens": 1000, "completion_tokens": 500, "total_tokens": 1500}
        raw = json.dumps(envelope).encode()

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, _limit=-1):
                return raw
        return Response()


@pytest.fixture()
def ui(tmp_path):
    d = tmp_path / "ui"
    d.mkdir()
    return d


@pytest.fixture()
def repo(tmp_path):
    root = tmp_path / "repo"
    root.mkdir()
    (root / "notes.py").write_text("NOTES = []\n")
    return root


@pytest.fixture()
def http(monkeypatch):
    script = PassScript({"OMNI": stage_output("OMNI")},
                        critiques={("META", 1): [finding(kind="unknown", severity="material",
                                                         needs_operator=True, question=Q)]})
    fake = FakeHTTP(script)
    monkeypatch.setattr("capt_runtime.http_client.open_url", fake)
    monkeypatch.setattr("desktop.prompt_compiler_provider.resolve_secret", lambda *_a, **_k: SECRET)
    return fake


def _compiler(ui):
    sel = PromptCompilerSelection(PROVIDER, MODEL, "https://api.example.invalid/v1", "remote", "keychain:x", True)
    return _compiler_from_selection(sel, ui)


def _relay(store, ui):
    # The production factory wraps each route in FailoverPromptCompiler.
    return RuntimeCommandService(store, "operator", "session", runtime_service=RuntimeService(store),
                                 prompt_compiler=FailoverPromptCompiler([_compiler(ui)]))


def _start(relay, repo):
    p = _ok(relay.execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": "Fix the page layout so the header no longer overlaps the menu.",
        "targetRoot": str(repo), "promptIntelligence": "AUTO", "mode": "normal",
        "provider": PROVIDER, "model": MODEL, "requestedContextBudget": 32000, "requestedCapabilities": [],
        "remoteCompilationAuthorized": True}, "c1")))
    assert p["status"] == "clarification_required"
    return p


def _answer(relay, p, cid, **extra):
    return relay.execute(_cmd("answer_prompt_proposal_questions", {
        **_ref(p), "answers": [{"questionId": "UQ-1-1", "answer": "The settings page."}],
        "remoteCompilationAuthorized": True, **extra}, cid))


def _state(store, p):
    return store.require_state("prompt_proposal-" + p["proposalId"])


def _no_secret(store, p, *keys):
    blob = json.dumps(_state(store, p)) + "".join(json.dumps(store.idempotent_result(k)) for k in keys)
    assert SECRET not in blob and "upstream echoed" not in blob and "api.example.invalid" not in blob


# -- Fix 1: failure before dispatch (spend ceiling) ---------------------------

def test_spend_denial_before_dispatch_is_recorded_not_dispatched_and_survives_restart(tmp_path, ui, repo, http):
    # Two calls (OMNI draft, META critique 1) cost 2 * PER_CALL_USD; the
    # ceiling equals that, so the resume is denied before any transport.
    _policy(ui, ceiling=2 * PER_CALL_USD)
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    p = _start(_relay(store, ui), repo)
    assert http.posts == [("OMNI", "draft", 0), ("META", "critique", 1)]
    before = _state(store, p)
    assert before["compilerSession"]["metering"]["costUsd"] == pytest.approx(2 * PER_CALL_USD)
    detail = _rejected(_answer(_relay(store, ui), p, "a1"), "PROMPT_COMPILER_UNAVAILABLE_FOR_STEP: COST_CEILING_BREACHED")
    assert "accounting=not_dispatched" in detail
    assert len(http.posts) == 2  # denied before transport
    store.close()

    store = EventStore(ledger)  # restart
    state = _state(store, p)
    session = state["compilerSession"]
    assert session["answers"][0]["answer"] == "The settings page."           # answer kept
    assert session["lineage"] == before["compilerSession"]["lineage"]        # prior stage records kept
    assert state["stageRecords"] == before["stageRecords"]
    failure = session["failedAttempts"][-1]
    assert failure["code"] == "COST_CEILING_BREACHED"
    assert failure["transport"] == "not_dispatched" and failure["accounting"] == "not_dispatched"
    assert failure["attemptMetering"]["providerCalls"] == 0
    assert failure["commandId"] == "a1" and failure["action"] == "resume"
    assert failure["attemptId"] == "pi-advance:%s:%d" % (p["proposalId"], failure["proposalRevision"])
    assert failure["checkpoint"]["answers"] == 1
    assert failure["checkpoint"]["lineageEntries"] == len(before["compilerSession"]["lineage"])
    assert failure["checkpoint"]["lastLineage"]["stage"] == "META"
    # Inspectable by original identity, after restart, in the command receipt too.
    receipt = store.idempotent_result(failure["attemptId"])
    assert receipt["status"] == "failed" and receipt["failure"]["code"] == "COST_CEILING_BREACHED"
    assert session_spend(session)["costUsd"] == pytest.approx(2 * PER_CALL_USD)

    # Replaying the same failed command reports the same attempt; no call.
    relay = _relay(store, ui)
    detail = _rejected(_answer(relay, p, "a1"), failure["attemptId"])
    assert len(http.posts) == 2
    assert len(_state(store, p)["compilerSession"]["failedAttempts"]) == 1
    _no_secret(store, p, failure["attemptId"])

    # The operator raises the ceiling; a NEW resume dispatches once and the
    # session total counts every call exactly once.
    _policy(ui, ceiling=0.05)
    state = _state(store, p)
    r = _ok(relay.execute(_cmd("resume_prompt_proposal_compilation",
                               {**_ref(state), "remoteCompilationAuthorized": True}, "r1")))
    assert r["status"] == "ready_for_approval"
    resumed = http.posts[2:]
    assert resumed[0] == ("OMNI", "repair", 1)
    m = _state(store, p)["compilerSession"]["metering"]
    assert m["providerCalls"] == len(http.posts)
    assert m["costUsd"] == pytest.approx(len(http.posts) * PER_CALL_USD)
    assert session_spend(_state(store, p)["compilerSession"])["requests"] == len(http.posts)
    # Replay of the successful resume issues no further call.
    n = len(http.posts)
    replay = relay.execute(_cmd("resume_prompt_proposal_compilation",
                                {**_ref(state), "remoteCompilationAuthorized": True}, "r1"))
    # Either a duplicate receipt or the stale-revision refusal; never a dispatch.
    assert replay["status"] == "idempotent" or "PROMPT_PROPOSAL_REVISION_MISMATCH" in str(replay.get("detail"))
    replay = relay.execute(_cmd("resume_prompt_proposal_compilation",
                                {**_ref(_state(store, p)), "remoteCompilationAuthorized": True}, "r1"))
    # The session is complete, so a replay at the current revision is refused
    # as having nothing to resume; it never reaches a provider.
    assert replay["status"] == "rejected" and "PROMPT_PROPOSAL_NOTHING_TO_RESUME" in replay["detail"], replay
    assert len(http.posts) == n
    assert len(http.posts) == n
    store.close()


def test_missing_hosted_policy_is_denied_before_transport(tmp_path, ui, repo, http):
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _ok(_relay(store, ui).execute(_cmd("compile_prompt_proposal", {
        "originalPrompt": "Fix the page layout so the header no longer overlaps the menu.",
        "targetRoot": str(repo), "promptIntelligence": "AUTO", "mode": "normal",
        "provider": PROVIDER, "model": MODEL, "requestedContextBudget": 32000, "requestedCapabilities": [],
        "remoteCompilationAuthorized": True}, "c1")))
    assert p["status"] == "compiler_unavailable" and http.posts == []
    store.close()


# -- Fix 1: failure after possible transport ----------------------------------

@pytest.mark.parametrize("mode,code", [("timeout", "TIMEOUT"), ("http500", "HTTP_500")])
def test_failure_after_possible_transport_is_unknown_and_never_silently_retried(tmp_path, ui, repo, http, mode, code):
    _policy(ui)
    ledger = str(tmp_path / "ledger.db")
    store = EventStore(ledger)
    p = _start(_relay(store, ui), repo)
    before = _state(store, p)
    # The resume completes OMNI repair 1 and META critique 2, then the OMNI
    # repair 2 request is sent and its outcome is lost.
    http.script.critiques[("META", 2)] = [finding(kind="weak_spot", severity="material")]
    http.fail[("OMNI", "repair", 2)] = mode
    detail = _rejected(_answer(_relay(store, ui), p, "a1"), "PROMPT_COMPILER_UNAVAILABLE_FOR_STEP: " + code)
    assert "accounting=unknown" in detail
    sent = len(http.posts)
    assert http.posts[-1] == ("OMNI", "repair", 2)
    store.close()

    store = EventStore(ledger)
    relay = _relay(store, ui)
    session = _state(store, p)["compilerSession"]
    failure = session["failedAttempts"][-1]
    assert (failure["code"], failure["transport"], failure["accounting"]) == (code, "sent", "unknown")
    assert (failure["stage"], failure["step"], failure["passNo"]) == ("OMNI", "repair", 2)
    # Two calls completed inside the failed attempt; their priced usage is kept
    # once, separately from the committed lineage (which did not advance).
    assert failure["attemptMetering"]["providerCalls"] == 2
    assert failure["attemptMetering"]["costUsd"] == pytest.approx(2 * PER_CALL_USD)
    assert session["lineage"] == before["compilerSession"]["lineage"]
    assert session["answers"][0]["answer"] == "The settings page."
    spend = session_spend(session)
    assert spend["requests"] == 2 + 2 + 1 and spend["unknownAttempts"] == 1
    assert spend["costUsd"] == pytest.approx(4 * PER_CALL_USD)
    _no_secret(store, p, failure["attemptId"], "idem-a1:failure")

    # No silent retry: a plain resume and a replay both refuse with zero calls.
    state = _state(store, p)
    _rejected(relay.execute(_cmd("resume_prompt_proposal_compilation",
                                 {**_ref(state), "remoteCompilationAuthorized": True}, "r1")),
              "PROMPT_COMPILER_PRIOR_OUTCOME_UNKNOWN")
    _rejected(_answer(relay, p, "a1"), failure["attemptId"])
    assert len(http.posts) == sent

    # Explicit acknowledgement: a new attempt identity, and the run completes.
    http.fail.clear()
    r = _ok(relay.execute(_cmd("resume_prompt_proposal_compilation", {
        **_ref(_state(store, p)), "remoteCompilationAuthorized": True, "acknowledgeIndeterminate": True}, "r2")))
    assert r["status"] == "ready_for_approval"
    final = _state(store, p)["compilerSession"]
    assert final["failedAttempts"][-1]["attemptId"] == failure["attemptId"]  # evidence retained
    assert final["metering"]["providerCalls"] == len(http.posts) - 3          # committed calls only
    total = session_spend(final)
    assert total["requests"] == len(http.posts)                               # every request once
    store.close()


def test_provider_reported_usage_on_invalid_reply_is_reconciled(tmp_path, ui, repo, http):
    _policy(ui)
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _start(_relay(store, ui), repo)
    http.fail[("OMNI", "repair", 1)] = "null_message"
    detail = _rejected(_answer(_relay(store, ui), p, "a1"), "PROMPT_COMPILER_UNAVAILABLE_FOR_STEP: STRUCTURED_RESPONSE_INVALID")
    assert "accounting=reconciled" in detail
    failure = _state(store, p)["compilerSession"]["failedAttempts"][-1]
    assert failure["transport"] == "sent" and failure["failedCallUsageKnown"] is True
    assert failure["attemptMetering"]["costUsd"] == pytest.approx(PER_CALL_USD)
    # Reconciled: a new resume may proceed without acknowledgement.
    http.fail.clear()
    r = _ok(_relay(store, ui).execute(_cmd("resume_prompt_proposal_compilation",
                                           {**_ref(_state(store, p)), "remoteCompilationAuthorized": True}, "r1")))
    assert r["status"] == "ready_for_approval"
    _no_secret(store, p)
    store.close()


def test_connection_refused_is_certain_and_reconciled(tmp_path, ui, repo, http):
    _policy(ui)
    store = EventStore(str(tmp_path / "ledger.db"))
    p = _start(_relay(store, ui), repo)
    http.fail[("OMNI", "repair", 1)] = "refused"
    detail = _rejected(_answer(_relay(store, ui), p, "a1"), "NETWORK_UNREACHABLE")
    assert "accounting=reconciled" in detail
    store.close()


# -- Fix 2: ceiling below / at, restart accounting -----------------------------

def _session(cost, calls):
    return {"metering": {"providerCalls": calls, "estimatedInputTokens": 0, "estimatedOutputTokens": 0,
                         "costUsd": cost}, "failedAttempts": []}


def test_ceiling_below_admits_and_at_ceiling_denies_before_transport(ui, http):
    _policy(ui, ceiling=0.01)
    compiler = _compiler(ui)
    compiler.governor_for(_session(0.0099999, 3)).check_pre_dispatch(10)
    with pytest.raises(BudgetCeilingExceeded, match="COST_CEILING_BREACHED"):
        compiler.governor_for(_session(0.01, 3)).check_pre_dispatch(10)
    # Request ceiling is the configured one, counted from durable totals.
    _policy(ui, ceiling=0.01, requests=4)
    compiler.governor_for(_session(0.0, 3)).check_pre_dispatch(10)
    with pytest.raises(BudgetCeilingExceeded, match="REQUEST_CEILING_BREACHED"):
        compiler.governor_for(_session(0.0, 4)).check_pre_dispatch(10)


def test_governor_is_seeded_from_durable_session_not_process(ui, http):
    _policy(ui)
    compiler = _compiler(ui)
    session = _session(0.004, 5)
    session["failedAttempts"] = [sanitize_failure({"code": "TIMEOUT", "transport": "sent",
                                                   "attemptMetering": {"providerCalls": 2, "costUsd": 0.002}})]
    g = compiler.governor_for(session)
    assert (g.consumed_requests, round(g.consumed_cost_usd, 6)) == (8, 0.006)
    # A fresh process (new compiler object) sees the same totals: nothing resets.
    g2 = _compiler(ui).governor_for(json.loads(json.dumps(session)))
    assert (g2.consumed_requests, round(g2.consumed_cost_usd, 6)) == (8, 0.006)
    assert _compiler(ui).governor_for(None).consumed_requests == 0


# -- Fix 2: policy validation -----------------------------------------------

def test_local_limits_are_separate_and_hosted_has_no_implicit_allowance(ui):
    assert limits_for("local", "mtplx", "m", None).max_cost_usd is None
    assert limits_for("local", "mtplx", "m", None).max_requests == 32
    _policy(ui, local={"maxRequestsPerSession": 7, "maxTokensPerSession": 5000})
    local = limits_for("local", "mtplx", "m", ui)
    assert (local.max_requests, local.max_tokens, local.max_cost_usd) == (7, 5000, None)
    hosted = limits_for("remote", PROVIDER, MODEL, ui)
    assert hosted.max_cost_usd == 0.05 and hosted.pricing == (0.5, 1.5)
    for provider, model in ((PROVIDER, "other-model"), ("other", MODEL)):
        with pytest.raises(CompilerPolicyError) as e:
            limits_for("remote", provider, model, ui)
        assert e.value.code == "HOSTED_COMPILER_SPEND_POLICY_MISSING"
    with pytest.raises(CompilerPolicyError):
        limits_for("remote", PROVIDER, MODEL, None)


@pytest.mark.parametrize("mutate", [
    lambda d: d.update(schema="v0"),
    lambda d: d.update(extra=True),
    lambda d: d["hosted"][0].update(maxCostUsdPerSession=0),
    lambda d: d["hosted"][0].update(maxCostUsdPerSession=-1),
    lambda d: d["hosted"][0].update(maxCostUsdPerSession=float("nan")),
    lambda d: d["hosted"][0].update(maxCostUsdPerSession=True),
    lambda d: d["hosted"][0].update(maxCostUsdPerSession=5.01),
    lambda d: d["hosted"][0].pop("inputUsdPerMillionTokens"),
    lambda d: d["hosted"][0].pop("maxCostUsdPerSession"),
    lambda d: d["hosted"][0].update(model="*"),
    lambda d: d["hosted"][0].update(maxRequestsPerSession=0),
    lambda d: d["hosted"][0].update(maxRequestsPerSession=1.5),
    lambda d: d["hosted"][0].update(unexpected=1),
    lambda d: d["hosted"].append(dict(d["hosted"][0])),
    lambda d: d.update(local={"maxCostUsdPerSession": 1}),
])
def test_invalid_policy_is_rejected(mutate):
    doc = {"schema": "capt.prompt-compiler-policy/1",
           "hosted": [{"provider": PROVIDER, "model": MODEL, "maxCostUsdPerSession": 0.05,
                       "inputUsdPerMillionTokens": 0.5, "outputUsdPerMillionTokens": 1.5}]}
    mutate(doc)
    with pytest.raises(CompilerPolicyError) as e:
        validate_policy(doc)
    assert e.value.code == "COMPILER_POLICY_INVALID"


def test_unreadable_policy_fails_closed_before_transport(tmp_path, ui, repo, http):
    (ui / "prompt-compiler-policy.json").write_text("{not json")
    with pytest.raises(CompilerPolicyError) as e:
        _compiler(ui).compile(PromptCompileRequest(original_prompt="x", pass_action="start",
                                                   remote_compilation_authorized=True))
    assert e.value.code == "COMPILER_POLICY_UNREADABLE" and http.posts == []


def test_policy_cli_check(tmp_path, capsys):
    good = tmp_path / "p.json"
    good.write_text(json.dumps({"schema": "capt.prompt-compiler-policy/1", "hosted": []}))
    assert policy_main(["check", str(good)]) == 0
    bad = tmp_path / "b.json"
    bad.write_text(json.dumps({"schema": "capt.prompt-compiler-policy/1", "hosted": [{"provider": "x"}]}))
    assert policy_main(["check", str(bad)]) == 1


# -- sanitization units ----------------------------------------------------------

def test_failure_record_is_allowlisted():
    raw = {"code": "TIMEOUT", "stage": "OMNI", "step": "repair", "passNo": 2, "transport": "sent",
           "attemptMetering": {"providerCalls": 1, "costUsd": 0.001}, "message": SECRET,
           "providerCodes": ["deepseek: TIMEOUT", "x: " + SECRET]}
    rec = sanitize_failure(raw)
    assert SECRET not in json.dumps(rec) and "message" not in rec
    assert rec["providerCodes"] == ["deepseek: TIMEOUT"]
    assert sanitize_failure({"code": "bad code " + SECRET})["code"] == "UNKNOWN_FAILURE"
    assert sanitize_failure({"stage": "<script>"})["stage"] is None
    assert failure_code(ValueError(SECRET)) == "STRUCTURED_RESPONSE_INVALID"
    assert failure_code(BudgetCeilingExceeded("COST_CEILING_BREACHED: $1 >= $1")) == "COST_CEILING_BREACHED"
    assert accounting_for("not_dispatched", "COST_CEILING_BREACHED", 0, False) == "not_dispatched"
    assert accounting_for("not_dispatched", "COST_CEILING_BREACHED", 2, False) == "reconciled"
    assert accounting_for("sent", "TIMEOUT", 0, False) == "unknown"
    assert accounting_for("sent", "HTTP_401", 0, False) == "reconciled"
    assert accounting_for("sent", "HTTP_429", 0, False) == "unknown"


def test_failover_never_switches_provider_after_this_attempt_spent(ui, monkeypatch):
    calls = []

    class Spent:
        _provider = type("P", (), {"provider_id": "first", "endpoint_class": "local"})()

        def compile(self, request):
            exc = ValueError("bad")
            exc.capt_failure = {"code": "STRUCTURED_RESPONSE_INVALID", "transport": "completed",
                                "attemptMetering": {"providerCalls": 2}}
            calls.append("first")
            raise exc

    class Second:
        _provider = type("P", (), {"provider_id": "second", "endpoint_class": "local"})()

        def compile(self, request):
            calls.append("second")
            raise AssertionError("must not fail over")

    proposal = FailoverPromptCompiler([Spent(), Second()]).compile(PromptCompileRequest(
        original_prompt="Write an incident report for yesterday's provider outage."))
    assert calls == ["first"] and proposal.status == "compiler_unavailable"
    assert proposal.failure["attemptMetering"]["providerCalls"] == 2
