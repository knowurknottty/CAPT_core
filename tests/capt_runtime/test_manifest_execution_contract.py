"""Offline unit witnesses for the manifest validation/accounting layer.

These do not qualify runtime admission, approval, durability or transport.
Fixtures are synthetic and deliberately contain no production material.
"""
import copy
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
                    generated_tokens=7, max_cost_nano_usd=100, execution_seconds=60)

    return dict(version=1, schedule_hash=digest(SCHEDULE), call_list_hash=digest(CALL_LIST),
                spec_hash=H, compiler_hash=H, tokenizer_hash=H, validator_hash=H,
                build_hash=H, credential_identity=H, code_commit=COMMIT,
                phase="fixture", model="synthetic/model", endpoint="fixture/fp8",
                precision="fp8", route_hash=H, expires_at_epoch=2_000_000_000,
                logical_ceiling=3, attempt_ceiling=9, token_ceiling=30,
                cost_ceiling_nano_usd=300, max_open_tasks=2, max_open_calls=2,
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
                           ("token_ceiling", -1), ("cost_ceiling_nano_usd", 299),
                           ("token_ceiling", 29), ("attempt_ceiling", 8),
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


if __name__ == "__main__":
    unittest.main()
