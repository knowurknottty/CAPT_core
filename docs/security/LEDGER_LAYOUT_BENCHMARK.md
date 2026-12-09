# Synthetic SQLite ledger-layout benchmark

Run locally with `python3 scripts/benchmark_synthetic_ledger_layout.py`. It
does not accept paths and creates, measures, then removes disposable synthetic
databases. It does not open CAPT stores or use keys, provider state or services.

Five namespaces, 3,000 initial 200-byte events each; five concurrent writers
append 200 events each (one row per transaction), while two readers each make
750 namespace-scoped latest-25 queries over a fixed original sequence prefix.
The benchmark verifies returned payloads and sequences and final row counts.
WAL, synchronous FULL, one discarded warm-up and three rotated measured
repetitions. Example arm64 macOS 26.4.1 / SQLite 3.53.4:

| Layout | Read p50/p95 ms | Write p50/p95 ms | Checkpointed pages / bytes |
|---|---:|---:|---:|
| Mixed, unindexed | 2.841 / 3.268 | 0.047 / 0.088 | 847 / 3,469,312 |
| Mixed, namespace index | 0.072 / 0.134 | 0.065 / 0.128 | 901 / 3,690,496 |
| Separate, same index per database | 0.066 / 0.300 | 0.233 / 1.052 | 913 / 3,739,648 |

Indexing removed most of the read cost. Separate storage did not
consistently beat indexed mixed storage and had a worse observed write
tail here. The case for a split is independence of authority and data,
not a blanket speed claim. This comparison excludes CAPT cryptography,
projections, outbox, cold-cache results, and WAL peak size; scheduling and
the read/write overlap differed as each topology completed its work.
