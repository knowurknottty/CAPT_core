import concurrent.futures as f

"""Operator-only benchmark; uses disposable generated SQLite data, no inputs."""
import platform
import sqlite3 as sql
import statistics
import tempfile
import threading
import time
from pathlib import Path

NS = 5
N = 3000
WR = 200
RD = 750


def pcts(a):
    s = sorted(a)
    return [round(statistics.median(s), 3), round(s[(len(s) * 95 + 99) // 100 - 1], 3)]


def run(mode):
    with tempfile.TemporaryDirectory(prefix="capt-ledger-synth-") as td:
        paths = [Path(td) / f"{n}.db" for n in range(NS if mode == "separate" else 1)]
        blob = b"x" * 200

        def conn(n):
            c = sql.connect(
                paths[n if mode == "separate" else 0], isolation_level=None, timeout=10
            )
            c.execute("pragma synchronous=FULL")
            return c

        def put(c, n, i):
            c.execute("insert into events(ns,seq,payload) values(?,?,?)", (n, i, blob))

        for j, p in enumerate(paths):
            with conn(j) as c:
                c.execute("pragma journal_mode=WAL")
                c.execute(
                    "create table events(id integer primary key, ns integer not null, seq integer not null, payload blob not null)"
                )
                if mode in ("indexed", "separate"):
                    c.execute("create index scoped on events(ns,seq)")
                c.execute("begin")
                for n in [j] if mode == "separate" else range(NS):
                    for i in range(N):
                        put(c, n, i)
                c.commit()
            c.close()

        def get(c, n):
            return c.execute(
                "select seq,payload from events where ns=? and seq<? order by seq desc limit 25",
                (n, N),
            ).fetchall()

        with conn(0) as c:
            plan = c.execute(
                "explain query plan select seq,payload from events where ns=? and seq<? order by seq desc limit 25",
                (0, N),
            ).fetchall()[-1][-1]
        c.close()
        gate = threading.Barrier(NS + 2)

        def worker(write, slot):
            cs = (
                [conn(k) for k in range(NS)]
                if not write and mode == "separate"
                else [conn(slot % NS)]
            )
            lat = []
            gate.wait()
            for i in range(WR if write else RD):
                n = slot if write else (i + slot) % NS
                c = cs[n] if len(cs) > 1 else cs[0]
                tick = time.perf_counter_ns()
                if write:
                    put(c, n, N + i)
                else:
                    rows = get(c, n)
                    assert (
                        len(rows) == 25
                        and rows[0] == (N - 1, blob)
                        and rows[-1] == (N - 25, blob)
                    )
                lat.append((time.perf_counter_ns() - tick) / 1e6)
            for c in cs:
                c.close()
            return lat

        t = time.perf_counter()
        with f.ThreadPoolExecutor(max_workers=NS + 2) as pool:
            tasks = [pool.submit(worker, True, k) for k in range(NS)] + [
                pool.submit(worker, False, k) for k in range(2)
            ]
            res = [t.result() for t in tasks]
        elapsed = time.perf_counter() - t
        pages = 0
        for j, p in enumerate(paths):
            with conn(j) as c:
                c.execute("pragma wal_checkpoint(TRUNCATE)").fetchall()
                pages += c.execute("pragma page_count").fetchone()[0]
                assert c.execute("select count(*) from events").fetchone()[0] == (
                    N + WR
                ) * (1 if mode == "separate" else NS)
            c.close()
        return (
            sum(res[:NS], []),
            sum(res[NS:], []),
            elapsed,
            pages,
            sum(p.stat().st_size for p in paths),
            plan,
        )


if __name__ == "__main__":
    print(platform.machine(), platform.mac_ver()[0], sql.sqlite_version)
    modes = ["scan", "indexed", "separate"]
    grouped = {m: [] for m in modes}
    for t in range(4):
        for m in modes[t % 3 :] + modes[: t % 3]:
            grouped[m].append(run(m))
    for m, v in grouped.items():
        v = v[1:]
        print(
            m,
            "write",
            pcts(sum([x[0] for x in v], [])),
            "read",
            pcts(sum([x[1] for x in v], [])),
            "elapsed_s",
            [round(x[2], 3) for x in v],
            "pages bytes plan",
            v[0][3:],
        )
