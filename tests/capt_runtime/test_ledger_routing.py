from __future__ import annotations

import base64
from dataclasses import replace
import os
from pathlib import Path

import pytest

from capt_runtime.ledger_routing import LedgerRoute, LedgerRouteDenied, LedgerRoutingFixture
from capt_runtime.services import RuntimeService
from test_ledger import _mission_cmd, _valid_mission_spec


ROUTES = (
    LedgerRoute("development", "fixture-dev", "dev-operator"),
    LedgerRoute("meetings", "fixture-meetings", "meeting-operator"),
    LedgerRoute("production", "fixture-prod", "prod-operator"),
    LedgerRoute("project-alpha", "fixture-alpha", "project-operator"),
    LedgerRoute("project-beta", "fixture-beta", "project-operator"),
)


@pytest.fixture(autouse=True)
def ephemeral_key(monkeypatch):
    monkeypatch.setenv("CAPT_STATE_KEY_B64", base64.b64encode(os.urandom(32)).decode())


def test_exact_routes_keep_same_ids_and_idempotency_independent(tmp_path):
    legacy = tmp_path / "runtime.db"
    legacy.write_bytes(b"legacy data not to be opened")
    with LedgerRoutingFixture(ROUTES) as fixture:
        for index, route in enumerate(ROUTES):
            store = fixture.select(route.namespace, audience=route.audience)
            assert store.head_sequence() == 0
            spec = _valid_mission_spec()
            spec["rawRequest"] = f"Route {index}"
            assert RuntimeService(store).create_mission(spec, _mission_cmd())["status"] == "applied"
            assert store.head_sequence() == 1
        paths = [Path(fixture.select(r.namespace, audience=r.audience).path) for r in ROUTES]
        assert len({p.stat().st_ino for p in paths}) == len(ROUTES)
        for index, route in enumerate(ROUTES):
            store = fixture.select(route.namespace, audience=route.audience)
            assert store.read_stream("mission-m1")[0]["payload"]["missionSpec"]["rawRequest"] == f"Route {index}"
    assert all(not p.exists() for p in paths)
    assert legacy.read_bytes() == b"legacy data not to be opened"


@pytest.mark.parametrize("namespace,audience", [
    ("unknown", "dev-operator"), ("development", "prod-operator"),
    (None, "dev-operator"), ("development", None), ("../development", "dev-operator"),
])
def test_routing_refuses_missing_unknown_and_wrong_audience(namespace, audience):
    with LedgerRoutingFixture(ROUTES) as fixture:
        with pytest.raises(LedgerRouteDenied):
            fixture.select(namespace, audience=audience)


@pytest.mark.parametrize("routes", [
    (), (ROUTES[0], ROUTES[0]),
    (ROUTES[0], replace(ROUTES[1], ledger_id=ROUTES[0].ledger_id)),
    (replace(ROUTES[0], namespace="../existing"),),
])
def test_no_registry_alias_or_duplicates(routes):
    with pytest.raises(LedgerRouteDenied):
        LedgerRoutingFixture(routes)


def test_requires_fixture_key(monkeypatch):
    monkeypatch.delenv("CAPT_STATE_KEY_B64")
    with pytest.raises(LedgerRouteDenied, match="fixture key"):
        LedgerRoutingFixture(ROUTES)


@pytest.mark.parametrize("alias", ["hard-link", "symbolic-directory", "symbolic-sidecar"])
def test_path_identity_rejects_alias(alias):
    with LedgerRoutingFixture(ROUTES) as fixture:
        p = Path(fixture.select("development", audience="dev-operator").path)
        q = Path(fixture.select("meetings", audience="meeting-operator").path)
        if alias == "hard-link":
            os.link(p, p.with_suffix(".alias"))
        elif alias == "symbolic-directory":
            p.parent.rename(p.parent.with_suffix(".displaced"))
            p.parent.symlink_to(q.parent, target_is_directory=True)
        else:
            p.with_name("runtime.db-journal").symlink_to(q)
        with pytest.raises(LedgerRouteDenied):
            fixture.select("development", audience="dev-operator")


def test_source_ref_is_scoped_non_mutating_and_binds_prefix():
    with LedgerRoutingFixture(ROUTES) as fixture:
        source = fixture.select("meetings", audience="meeting-operator")
        target = fixture.select("project-alpha", audience="project-operator")
        RuntimeService(source).create_mission(_valid_mission_spec(), _mission_cmd())
        ref = fixture.evidence_ref("meetings", audience="meeting-operator", sequence=1)
        assert fixture.verify_evidence_ref("meetings", audience="meeting-operator", ref=ref)
        assert not fixture.verify_evidence_ref("project-alpha", audience="project-operator", ref=ref)
        assert not fixture.verify_evidence_ref(
            "meetings", audience="meeting-operator", ref=replace(ref, source_payload_digest="tampered"),
        )
        with pytest.raises(LedgerRouteDenied):
            fixture.verify_evidence_ref("meetings", audience="project-operator", ref=ref)
        assert target.head_sequence() == 0 and target.all_aggregates() == []


@pytest.mark.skipif(not os.environ.get("CAPT_BENCH_LEDGER"), reason="opt-in timing benchmark")
def test_benchmark_equivalent_target_queries():
    from statistics import median
    from time import perf_counter_ns

    target = ROUTES[3]
    mixed = LedgerRoute("mixed", "fixture-mixed", "benchmark-operator")
    with LedgerRoutingFixture((*ROUTES, mixed)) as fixture:
        baseline = fixture.select(mixed.namespace, audience=mixed.audience)
        for route in ROUTES:
            store = fixture.select(route.namespace, audience=route.audience)
            writer = RuntimeService(store)
            mixed_writer = RuntimeService(baseline)
            for index in range(300):
                mission = f"{route.namespace}-{index}"
                spec, cmd = _valid_mission_spec(mission), _mission_cmd(mission)
                writer.create_mission(spec, cmd)
                mixed_writer.create_mission(spec, cmd)

        def local_query():
            store = fixture.select(target.namespace, audience=target.audience)
            return [row for row in store.all_aggregates() if row[0].startswith("mission-project-alpha-")]

        def mixed_query():
            store = fixture.select(mixed.namespace, audience=mixed.audience)
            return [row for row in store.all_aggregates() if row[0].startswith("mission-project-alpha-")]

        def local_indexed():
            store = fixture.select(target.namespace, audience=target.audience)
            return store.read_stream("mission-project-alpha-12")[0]["payload"]

        def mixed_indexed():
            store = fixture.select(mixed.namespace, audience=mixed.audience)
            return store.read_stream("mission-project-alpha-12")[0]["payload"]

        for name, queries in (
            ("aggregate scan", (local_query, mixed_query)),
            ("indexed stream", (local_indexed, mixed_indexed)),
        ):
            assert queries[0]() == queries[1]()
            times = [[], []]
            for index in range(225):
                for which in (index % 2, 1 - index % 2):
                    started = perf_counter_ns()
                    queries[which]()
                    if index >= 25:
                        times[which].append((perf_counter_ns() - started) / 1_000_000)
            stats = [(round(median(t), 4), round(sorted(t)[189], 4)) for t in times]
            print(f"{name}: local/mixed p50/p95 ms {stats}")
