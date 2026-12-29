"""Offline unit witnesses for the manifest validation/accounting layer.

These do not qualify runtime admission, approval, durability or transport.
Fixtures are synthetic and deliberately contain no production material.
"""
import json
import unittest

from capt_runtime.manifest_execution_contract import (
    Liability, ManifestDenied, digest, load_manifest,
)

SCHEDULE = b"synthetic schedule"
CALL_LIST = b"synthetic call list"
COMMIT = "1" * 40
H = digest(b"synthetic commitment")


def candidate():
    def row(r, task, seq):
        return dict(row_id=r, task_id=task, task_sequence=seq, row_sequence=1,
                    task_hash=H)

    def call(i, row_id, wave, parents=()):
        return dict(invocation_id=i, row_id=row_id, wave=wave, parents=list(parents),
                    fallbacks=[], reissues=[i + "-R1", i + "-R2"],
                    derivation_hash=H, input_tokens=2, overhead_tokens=1,
                    generated_tokens=7, max_cost_units=100, execution_seconds=60,
                    call_sequence=int(i[1:]), chain_index=1, step=wave, call_role="work",
                    role_id="generic", artifact_order=[], max_visible_artifact=2)

    return dict(version=2, schedule_hash=digest(SCHEDULE), call_list_hash=digest(CALL_LIST),
                spec_hash=H, compiler_hash=H, tokenizer_hash=H, validator_hash=H,
                build_hash=H, credential_identity=H, code_commit=COMMIT,
                phase="fixture", model="synthetic/model", endpoint="fixture/fp8",
                precision="fp8", route_hash=H, expires_at_epoch=2_000_000_000,
                logical_ceiling=3, attempt_ceiling=9, token_ceiling=30,
                cost_ceiling_units=300, max_open_tasks=2, max_open_calls=2,
                rows=[row("r1", "t1", 1), row("r2", "t2", 2)],
                calls=[call("c1", "r1", 1), call("c2", "r1", 2, ("c1",)),
                       call("c3", "r2", 1)])


def load(obj=None, **over):
    raw = json.dumps(candidate() if obj is None else obj, sort_keys=True,
                     separators=(",", ":")).encode()
    params = dict(expected_digest=digest(raw), running_commit=COMMIT,
                  schedule_bytes=SCHEDULE, call_list_bytes=CALL_LIST)
    params.update(over)
    return load_manifest(raw, **params)


class TestManifestContract(unittest.TestCase):
    def test_positive(self):
        m = load()
        self.assertEqual(m.calls["c1"].token_limit, 10)
        self.assertEqual(m.attempts["c2-R2"], "c2")
        self.assertEqual(len(m.attempts), 9)
        self.assertEqual(m.calls["c2"].parents, ("c1",))

    def test_immutable(self):
        m = load()
        with self.assertRaises(TypeError):
            m.calls["other"] = m.calls["c1"]
        with self.assertRaises(AttributeError):
            m.calls["c1"].generated_tokens = 99

    def test_wrong_digest(self):
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_DIGEST"):
            load(expected_digest=H)

    def test_one_byte_mutation(self):
        raw = json.dumps(candidate()).encode()
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_DIGEST"):
            load_manifest(raw + b" ", expected_digest=digest(raw), running_commit=COMMIT,
                          schedule_bytes=SCHEDULE, call_list_bytes=CALL_LIST)

    def test_wrong_source_files(self):
        for key in ("schedule_bytes", "call_list_bytes"):
            with self.subTest(key=key), self.assertRaises(ManifestDenied):
                load(**{key: b"changed"})

    def test_wrong_commit(self):
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_COMMIT"):
            load(running_commit="2"*40)

    def test_invalid_root(self):
        for key, value in [("version", True), ("logical_ceiling", False),
                           ("token_ceiling", -1), ("cost_ceiling_units", 299), ("cost_ceiling_units", 300000),
                           ("token_ceiling", 29), ("token_ceiling", 31), ("attempt_ceiling", 8),
                           ("logical_ceiling", 4), ("max_open_tasks", 3),
                           ("max_open_calls", 4), ("compiler_hash", "UNSET"),
                           ("route_hash", "UNSET"), ("provider_key", "bad")]:
            with self.subTest(key=key, value=value), self.assertRaises(ManifestDenied):
                obj = candidate()
                obj[key] = value
                load(obj)

    def test_duplicate_json_key(self):
        raw = json.dumps(candidate()).encode()
        raw = b'{"version":1,' + raw[1:]
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_DUPLICATE_KEY"):
            load_manifest(raw, expected_digest=digest(raw), running_commit=COMMIT,
                          schedule_bytes=SCHEDULE, call_list_bytes=CALL_LIST)

    def test_graph_refusals(self):
        cases = [
            (("parents", ["c3"]), "PARENT_BOUNDARY"),
            (("parents", ["c2"]), "PARENT_BOUNDARY"),
            (("parents", ["unknown"]), "PARENT_BOUNDARY"),
            (("fallbacks", ["c1"]), "PARENT_OVERLAP"),
            (("wave", 3), "WAVE_GAP"),
            (("row_id", "unknown"), "UNKNOWN_ROW"),
            (("reissues", ["c2-R3"]), "REISSUE_IDS"),
            (("reissues", ["c2-R1", "c2-R2", "c2-R3"]), "REISSUE_IDS"),
            (("derivation_hash", "UNSET"), "STRING"),
        ]
        for (key, val), code in cases:
            with self.subTest(key=key, val=val), self.assertRaisesRegex(ManifestDenied, code):
                obj = candidate()
                obj["calls"][1][key] = val
                load(obj)

    def test_cross_chain_parent(self):
        obj = candidate()
        obj["calls"][1]["chain_index"] = 2
        with self.assertRaisesRegex(ManifestDenied, "CHAIN_BOUNDARY"):
            load(obj)

    def test_duplicate_attempt_id(self):
        obj = candidate()
        obj["calls"][2]["invocation_id"] = "c1-R1"
        obj["calls"][2]["reissues"] = []
        with self.assertRaisesRegex(ManifestDenied, "ATTEMPT_DUPLICATE"):
            load(obj)

    def test_duplicate_row_position(self):
        obj = candidate()
        obj["rows"].append(dict(obj["rows"][0], row_id="duplicate"))
        with self.assertRaisesRegex(ManifestDenied, "ROW_DUPLICATE"):
            load(obj)

    def test_task_gap(self):
        obj = candidate()
        obj["rows"][1]["task_sequence"] = 3
        with self.assertRaisesRegex(ManifestDenied, "TASK_GAP"):
            load(obj)

    def test_unique_call_sequence(self):
        obj = candidate()
        obj["calls"][1]["call_sequence"] = 1
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_CALL_SEQUENCE"):
            load(obj)

    def test_work_immediate_ancestor_required(self):
        obj = candidate()
        obj["calls"][1]["parents"] = []
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_CHAIN_ANCESTRY"):
            load(obj)

    def test_work_fallback_required(self):
        obj = candidate()
        obj["calls"][2] = dict(obj["calls"][2], row_id="r1", wave=3, step=3, parents=["c2"])
        obj["rows"] = obj["rows"][:1]
        obj["max_open_tasks"] = 1
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_CHAIN_ANCESTRY"):
            load(obj)
        obj["calls"][2]["fallbacks"] = ["c1"]
        self.assertEqual(load(obj).calls["c3"].fallbacks, ("c1",))

    def test_finalizer_order_and_ancestry(self):
        obj = candidate()
        obj["rows"] = obj["rows"][:1]
        obj["max_open_tasks"] = 1
        obj["calls"][1].update(wave=1, step=1, chain_index=2, parents=[])
        obj["calls"][2].update(row_id="r1", wave=2, step=1, chain_index=0,
            call_role="finalizer", role_id="finalizer", artifact_order=["C2", "C1"], parents=["c2", "c1"])
        self.assertEqual(load(obj).calls["c3"].parents, ("c2", "c1"))
        obj["calls"][2]["parents"] = ["c1", "c2"]
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_FINALIZER_ANCESTRY"):
            load(obj)
        obj["calls"][2]["artifact_order"] = ["C1"]
        with self.assertRaisesRegex(ManifestDenied, "MANIFEST_ARTIFACT_ORDER"):
            load(obj)

    def test_unset_bundle_not_a_manifest(self):
        raw = b"call_sequence,prompt_hash,dispatchable\n1,UNSET,NO\n"
        with self.assertRaises(ManifestDenied):
            load_manifest(raw, expected_digest=digest(raw), running_commit=COMMIT,
                          schedule_bytes=SCHEDULE, call_list_bytes=CALL_LIST)


class TestLiability(unittest.TestCase):
    def setUp(self):
        self.c = load().calls["c1"]

    def reserve(self, ledger=Liability(0, 0), tokens=30, cost=300):
        return ledger.reserve(self.c, token_ceiling=tokens, cost_ceiling=cost)

    def test_reserve_and_settle(self):
        held = self.reserve(self.reserve())
        self.assertEqual(held, Liability(20, 200))
        self.assertEqual(held.settle(self.c, reported_tokens=2, reported_cost=10,
                                     indeterminate=False), Liability(12, 110))

    def test_open_reservations_count(self):
        held = self.reserve()
        for tokens, cost, code in [(19, 200, "TOKEN_LIABILITY"), (20, 199, "COST_LIABILITY")]:
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.reserve(held, tokens, cost)

    def test_unknown_component_retained(self):
        held = self.reserve()
        self.assertEqual(held.settle(self.c, reported_tokens=3, reported_cost=None,
                                     indeterminate=False), Liability(3, 100))
        self.assertEqual(held.settle(self.c, reported_tokens=None, reported_cost=25,
                                     indeterminate=False), Liability(10, 25))

    def test_indeterminate_retains_full(self):
        held = self.reserve()
        self.assertEqual(held.settle(self.c, reported_tokens=0, reported_cost=0,
                                     indeterminate=True), held)

    def test_overrun_not_clipped(self):
        held = self.reserve()
        for indeterminate in (True, False):
            with self.subTest(indeterminate=indeterminate):
                self.assertEqual(held.settle(self.c, reported_tokens=12, reported_cost=120,
                                             indeterminate=indeterminate), Liability(12, 120))

    def test_no_reservation(self):
        with self.assertRaisesRegex(ManifestDenied, "RESERVATION_MISSING"):
            Liability(0, 0).settle(self.c, reported_tokens=0, reported_cost=0,
                                   indeterminate=False)

    def test_invalid_numbers(self):
        for value in (-1, True, float("nan"), 2**63):
            with self.subTest(value=value), self.assertRaises(ManifestDenied):
                Liability(value, 0)




from capt_runtime.manifest_execution_admission import Attempt, evaluate_admission


class TestAdmissionPolicy(unittest.TestCase):
    def setUp(self):
        self.manifest = load()
        self.now = 100000
        self.done = Attempt("succeeded", self.now - 3, self.now - 2, H, 0, 0)
        self.open = Attempt("started", self.now - 3)
        self.failed = Attempt("failed", self.now - 3, self.now - 2, H, 0, 0)
        self.zero = Attempt("refused_zero_proven", self.now - 3, self.now - 2, H)
        self.unknown = Attempt("indeterminate", self.now - 3, self.now - 2, H)

    def admit(self, i, **over):
        args = dict(attempt_id=i, now_epoch=self.now, revoked=False, attempts={},
                    omitted=frozenset(), stopped_rows=frozenset(), liability=Liability(0, 0))
        args.update(over)
        return evaluate_admission(self.manifest, **args)

    def test_first_and_interleaved_tasks(self):
        self.assertEqual(self.admit("c1").projected_liability, Liability(10, 100))
        self.assertEqual(self.admit("c3", attempts={"c1": self.open},
                                    liability=Liability(10, 100)).projected_liability,
                         Liability(20, 200))
        self.assertEqual(self.admit("c2", attempts={"c1": self.done, "c3": self.open},
                                    liability=Liability(10, 100)).invocation.invocation_id, "c2")

    def test_replay_expiry_revocation_and_unknown(self):
        cases = [("c1", {"attempts": {"c1": self.done}}, "REPLAY"),
                 ("c1", {"revoked": True}, "REVOKED"),
                 ("c1", {"now_epoch": self.manifest.expires_at_epoch}, "EXPIRED"),
                 ("other", {}, "UNKNOWN_ATTEMPT")]
        for i,args,code in cases:
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.admit(i, **args)

    def test_task_and_wave_order(self):
        for i,args,code in [("c3", {}, "TASK_ORDER"), ("c2", {}, "WAVE_ORDER"),
                            ("c2", {"attempts": {"c1": self.open},
                                    "liability": Liability(10,100)}, "WAVE_ORDER")]:
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.admit(i, **args)

    def test_same_wave_first_attempt_order(self):
        obj = candidate()
        obj["calls"][1].update(wave=1, parents=[], chain_index=2, step=1)
        self.manifest = load(obj)
        with self.assertRaisesRegex(ManifestDenied, "CALL_ORDER"):
            self.admit("c2")
        self.assertEqual(self.admit("c2", attempts={"c1": self.open},
                                    liability=Liability(10,100)).attempt_id, "c2")

    def test_finalizer_required_only_if_valid_artifact_exists(self):
        obj = candidate()
        obj["calls"][1].update(chain_index=0, step=1, call_role="finalizer",
                               role_id="finalizer", artifact_order=["C1"])
        self.manifest = load(obj)
        with self.assertRaisesRegex(ManifestDenied, "FINALIZER_NOT_REQUIRED"):
            self.admit("c2", attempts={"c1": self.failed})
        self.assertEqual(self.admit("c2", attempts={"c1": self.done}).attempt_id, "c2")
        with self.assertRaisesRegex(ManifestDenied, "OMISSION_PREDICATE"):
            self.admit("c3", attempts={"c1": self.done}, omitted=frozenset({"c2"}))
        self.assertEqual(self.admit("c3", attempts={"c1": self.failed},
                                    omitted=frozenset({"c2"})).attempt_id, "c3")

    def test_failed_parent_permits_next_wave(self):
        self.assertEqual(self.admit("c2", attempts={"c1": self.failed}).attempt_id, "c2")

    def test_indeterminate_row_stops_other_row_continues(self):
        with self.assertRaisesRegex(ManifestDenied, "ROW_INDETERMINATE"):
            self.admit("c2", attempts={"c1": self.unknown}, liability=Liability(10,100))
        self.assertEqual(self.admit("c3", attempts={"c1": self.unknown},
                                   liability=Liability(10,100)).attempt_id, "c3")

    def test_reissue_states_and_order(self):
        self.assertEqual(self.admit("c1-R1", attempts={"c1": self.zero}).attempt_id, "c1-R1")
        self.assertEqual(self.admit("c1-R2", attempts={"c1": self.zero, "c1-R1": Attempt("never_dispatched_proven", self.now-2, self.now-1, H)}).attempt_id,
                         "c1-R2")
        for history, code in [({"c1": self.done}, "REISSUE_STATE"),
                              ({"c1": self.failed}, "REISSUE_STATE"),
                              ({"c1": self.open}, "REISSUE_STATE"),
                              ({}, "ATTEMPT_ORDER")]:
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.admit("c1-R1", attempts=history)
        with self.assertRaisesRegex(ManifestDenied, "ATTEMPT_ORDER"):
            self.admit("c1-R2", attempts={"c1": self.zero})

    def test_reissue_window(self):
        with self.assertRaisesRegex(ManifestDenied, "REISSUE_EXPIRED"):
            self.admit("c1-R1", attempts={"c1": self.zero},
                       now_epoch=self.zero.reserved_at_epoch + 86400)

    def test_settled_spending_cannot_disappear(self):
        settled = Attempt("succeeded", self.now-3, self.now-2, H, 3, 20)
        with self.assertRaisesRegex(ManifestDenied, "LIABILITY_UNDERSTATED"):
            self.admit("c3", attempts={"c1": settled})
        self.assertEqual(self.admit("c3", attempts={"c1": settled},
                         liability=Liability(3,20)).projected_liability, Liability(13,120))

    def test_immediate_exhaustion_fences_other_call(self):
        obj = candidate()
        obj["calls"][1].update(wave=1, parents=[], chain_index=2, step=1)
        self.manifest = load(obj)
        late = self.zero.reserved_at_epoch + 86400
        with self.assertRaisesRegex(ManifestDenied, "ROW_REISSUE_EXHAUSTED"):
            self.admit("c2", attempts={"c1": self.zero}, now_epoch=late)
        a = Attempt("refused_zero_proven", self.now-2, self.now-1, H)
        b = Attempt("refused_zero_proven", self.now-1, self.now, H)
        with self.assertRaisesRegex(ManifestDenied, "ROW_REISSUE_EXHAUSTED"):
            self.admit("c2", attempts={"c1": self.zero, "c1-R1": a, "c1-R2": b})

    def test_understated_holds(self):
        for a in [self.open, self.unknown]:
            with self.subTest(state=a.state), self.assertRaisesRegex(ManifestDenied, "LIABILITY_UNDERSTATED"):
                self.admit("c3", attempts={"c1": a}, liability=Liability(0,0))

    def test_two_independent_concurrency_caps(self):
        for key, code in [("max_open_tasks", "TASK_CONCURRENCY"),
                          ("max_open_calls", "CALL_CONCURRENCY")]:
            obj = candidate()
            obj[key] = 1
            self.manifest = load(obj)
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.admit("c3", attempts={"c1": self.open}, liability=Liability(10,100))

    def test_twelve_tasks_interleave_thirteenth_denied(self):
        obj = candidate()
        base_row, base_call = obj["rows"][0], obj["calls"][0]
        obj["rows"] = [dict(base_row, row_id=f"r{i}", task_id=f"t{i}", task_sequence=i)
                       for i in range(1,14)]
        obj["calls"] = [dict(base_call, invocation_id=f"c{i}", row_id=f"r{i}", call_sequence=i,
                             reissues=[f"c{i}-R1",f"c{i}-R2"]) for i in range(1,14)]
        obj.update(logical_ceiling=13, attempt_ceiling=39, token_ceiling=130,
                   cost_ceiling_units=1300, max_open_tasks=12,max_open_calls=13)
        self.manifest = load(obj)
        history = {}
        liability = Liability(0,0)
        for i in range(1,13):
            result = self.admit(f"c{i}", attempts=history, liability=liability)
            history[f"c{i}"] = self.open
            liability = result.projected_liability
        with self.assertRaisesRegex(ManifestDenied, "TASK_CONCURRENCY"):
            self.admit("c13", attempts=history, liability=liability)
        history["c1"] = self.done
        result = self.admit("c13", attempts=history, liability=liability)
        self.assertEqual(result.attempt_id, "c13")

    def test_omission_and_explicit_stop(self):
        with self.assertRaisesRegex(ManifestDenied, "OMISSION_PREDICATE"):
            self.admit("c1", omitted=frozenset({"c1"}))
        with self.assertRaisesRegex(ManifestDenied, "ROW_STOPPED"):
            self.admit("c1", stopped_rows=frozenset({"r1"}))

    def test_row_order_within_task(self):
        obj = candidate()
        obj["rows"][1].update(task_id="t1", task_sequence=1, row_sequence=2)
        obj["max_open_tasks"] = 1
        self.manifest = load(obj)
        with self.assertRaisesRegex(ManifestDenied, "ROW_ORDER"):
            self.admit("c3")
        self.assertEqual(self.admit("c3", attempts={"c1": self.done, "c2": self.done}).attempt_id, "c3")

    def test_zero_proof_cannot_report_nonzero_usage(self):
        for state in ("refused_zero_proven", "never_dispatched_proven"):
            for t, c in ((1, 0), (0, 1)):
                with self.subTest(state=state, tokens=t, cost=c), self.assertRaisesRegex(ManifestDenied, "MEA_ZERO_PROOF_CONFLICT"):
                    Attempt(state, self.now-3, self.now-2, H, t, c)

    def test_impossible_reissue_history(self):
        bad = Attempt("refused_zero_proven", self.now-4, self.now-2, H)
        with self.assertRaisesRegex(ManifestDenied, "REISSUE_HISTORY"):
            self.admit("c3", attempts={"c1": self.zero, "c1-R1": bad})

    def test_omission_after_attempt_denied(self):
        with self.assertRaisesRegex(ManifestDenied, "OMISSION_ALREADY_ATTEMPTED"):
            self.admit("c3", attempts={"c1": self.done}, omitted=frozenset({"c1"}))

    def test_projection_scope_and_future_time(self):
        for i,history,code in [("c1", {"unknown": self.done}, "PROJECTION_SCOPE"),
                               ("c1", {"c3": Attempt("started", self.now+1)}, "PROJECTION_TIME"),
                               ("c3", {"c1-R1": self.done}, "ATTEMPT_GAP")]:
            with self.subTest(code=code), self.assertRaisesRegex(ManifestDenied, code):
                self.admit(i, attempts=history)


if __name__ == "__main__":
    unittest.main()


def test_manifest_cache_is_immutable_bounded_and_does_not_bypass_pins():
    import pytest
    from capt_runtime.manifest_execution_contract import _parse_manifest
    _parse_manifest.cache_clear()
    try:
        first = load()
        second = load()
        assert first is second
        assert _parse_manifest.cache_info().hits == 1
        with pytest.raises(TypeError):
            first.attempts["foreign"] = "c1"
        # Warm cache must not authorize changed source bytes, digest or commit.
        for overrides, reason in (
            ({"schedule_bytes": SCHEDULE + b"x"}, "MANIFEST_SCHEDULE"),
            ({"call_list_bytes": CALL_LIST + b"x"}, "MANIFEST_CALL_LIST"),
            ({"expected_digest": H}, "MANIFEST_DIGEST"),
            ({"running_commit": "2" * 40}, "MANIFEST_COMMIT"),
        ):
            with pytest.raises(ManifestDenied, match=reason):
                load(**overrides)
        assert _parse_manifest.cache_info().currsize == 1
        for delta in range(1, 4):
            obj = candidate()
            obj["expires_at_epoch"] += delta
            assert load(obj).expires_at_epoch == obj["expires_at_epoch"]
        assert _parse_manifest.cache_info().currsize == 2
        assert load() == first and load() is not first
    finally:
        _parse_manifest.cache_clear()
