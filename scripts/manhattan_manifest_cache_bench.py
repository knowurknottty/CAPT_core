"""Offline manifest parser microbenchmark; no scientific inputs or ledger I/O.

Synthetic topology only. Times include source digest verification on every
load. Cold loads clear the cache before each call; warm loads retain it.
These are parser timings, NOT end-to-end phase throughput predictions.
"""
import json
import statistics
import time

from capt_runtime.manifest_execution_contract import digest, load_manifest, _parse_manifest

COMMIT = "1" * 40
H = digest(b"synthetic-only")
DESIGNS = (("SL", 1, 1), ("I1", 1, 8), ("I2", 2, 4), ("I4", 4, 2),
           ("I8", 8, 1), ("D4", 4, 2))


def synthetic_manifest(tasks, include_d4):
    rows, calls = [], []
    for task in range(1, tasks + 1):
        for row_seq, (cell, width, depth) in enumerate(
            DESIGNS if include_d4 else DESIGNS[:-1], 1
        ):
            rid = f"synthetic-{task}-{cell}"
            rows.append(dict(row_id=rid, task_id=f"T{task}", task_sequence=task,
                             row_sequence=row_seq, task_hash=H))
            tails = [[] for _ in range(width)]
            for step in range(1, depth + 1):
                for chain in range(1, width + 1):
                    ident = f"{rid}-C{chain}-T{step}"
                    prev = tails[chain - 1]
                    calls.append(call(ident, rid, step, chain, step, "work",
                                      f"D4-role-{chain}" if cell == "D4" else "generic",
                                      prev[:1], prev[1:], [], len(calls) + 1))
                    tails[chain - 1] = [ident, *prev]
            ident = f"{rid}-F"
            calls.append(call(ident, rid, depth + 1, 0, 1, "finalizer", "finalizer",
                              [t[0] for t in tails], [v for t in tails for v in t[1:]],
                              [f"C{k}" for k in range(1, width + 1)], len(calls) + 1))
    encode = lambda obj: json.dumps(obj, sort_keys=True, separators=(",", ":")).encode()
    schedule, call_list = encode(rows), encode(calls)
    manifest = dict(version=2, schedule_hash=digest(schedule), call_list_hash=digest(call_list),
                    spec_hash=H, compiler_hash=H, tokenizer_hash=H, validator_hash=H,
                    build_hash=H, credential_identity=H, code_commit=COMMIT,
                    phase="P1a" if tasks == 2 else "P1b" if include_d4 else "P2",
                    model="synthetic/model", endpoint="synthetic/route", precision="fp8",
                    route_hash=H, expires_at_epoch=2_000_000_000,
                    logical_ceiling=len(calls), attempt_ceiling=3 * len(calls),
                    token_ceiling=sum(c["input_tokens"] + c["overhead_tokens"] +
                                      c["generated_tokens"] for c in calls),
                    cost_ceiling_units=sum(c["max_cost_units"] for c in calls),
                    max_open_tasks=2, max_open_calls=8, rows=rows, calls=calls)
    raw = encode(manifest)
    return raw, dict(expected_digest=digest(raw), running_commit=COMMIT,
                     schedule_bytes=schedule, call_list_bytes=call_list)


def call(ident, rid, wave, chain, step, role, role_id, parents, fallbacks, order, seq):
    return dict(invocation_id=ident, row_id=rid, wave=wave, parents=parents, fallbacks=fallbacks,
                reissues=[ident + "-R1", ident + "-R2"], derivation_hash=H,
                input_tokens=16400 if role == "finalizer" else 3800,
                overhead_tokens=100, generated_tokens=7500, max_cost_units=100,
                execution_seconds=600, call_sequence=seq, chain_index=chain, step=step,
                call_role=role, role_id=role_id, artifact_order=order, max_visible_artifact=1500)


def measure(raw, kwargs, n, *, cold):
    times = []
    for _ in range(n):
        if cold:
            _parse_manifest.cache_clear()
        # Mimic decoding the stored manifest to a fresh bytes object; do not
        # let object identity or cached Python bytes hash explain the result.
        fresh = memoryview(raw).tobytes()
        before = time.perf_counter()
        result = load_manifest(fresh, **kwargs)
        times.append(time.perf_counter() - before)
    return len(result.calls), statistics.median(times), max(times)


def main():
    for tasks, d4 in ((2, True), (24, True), (180, False)):
        raw, kwargs = synthetic_manifest(tasks, d4)
        count, cold, cold_max = measure(raw, kwargs, 5, cold=True)
        count2, hot, hot_max = measure(raw, kwargs, 30, cold=False)
        assert count == count2
        print(json.dumps(dict(calls=count, manifest_bytes=len(raw),
                              cold_median_ms=round(1000 * cold, 3),
                              cold_max_ms=round(1000 * cold_max, 3),
                              warm_median_ms=round(1000 * hot, 3),
                              warm_max_ms=round(1000 * hot_max, 3),
                              median_speedup=round(cold / hot, 2))))
    _parse_manifest.cache_clear()


if __name__ == "__main__":
    main()
