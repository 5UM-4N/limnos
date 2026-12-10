# Quack benchmark

A small harness for measuring how Quack servers behave: a fixed suite (TPC-H and a dashboard mix) that later changes are compared against, plus concurrency probes: heavy reads on one and on two replicas, concurrent DuckLake writes, and how many sessions one server holds. It runs on the Compose stack plus [`compose.bench.yml`](compose.bench.yml), under its own Compose project (`limnos-bench` by default), so it does not touch a `make up` stack.

[`bench.py`](bench.py) starts only the Quack servers and their dependencies, not the gateway or the dbt worker. It starts each client ([`client.py`](client.py)) in its own container from the Quack image and prints the results as Markdown tables. `read`, `tpch` and `dashboard` also write them as JSON (see [Results](#results)). Each client connects to one replica over TLS, as the gateway does, so client CPU and memory stay out of the server's caps. Each client session is its own DuckDB instance (about 10 MB) holding one Quack connection, because cursors on one instance share a single Quack connection.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `QUACK_CPUS` | `3` | CPU quota per Quack replica. Two replicas with a quota model two servers of that size. |
| `QUACK_MEMORY_LIMIT` | `256MB` | DuckDB `memory_limit` per replica. Set it explicitly for a run, for example `768MB`. |
| `QUACK_MEM_CAP` | `1g` | Container memory cap per replica. Keep it above `QUACK_MEMORY_LIMIT`, and keep the replicas' total inside what Docker has free. |
| `BENCH_CLIENT_MEM` | `2g` | Memory cap for each client container. |
| `COMPOSE_PROJECT_NAME` | `limnos-bench` | Compose project to run under. |

Credentials come from `deploy/compose/.env`, which `up` writes with random secrets if it is missing, as `make up` does. Clients take the server's address, token and CA file from the replica they connect to.

## Run it

Run these from the repository root. Start the stack and load the synthetic table (20 million rows is about 375 MB of Parquet):

```bash
export QUACK_CPUS=3 QUACK_MEMORY_LIMIT=768MB QUACK_MEM_CAP=1g
```

```bash
python3 bench/bench.py up --replicas 1
```

```bash
python3 bench/bench.py load --rows 20000000
```

```bash
python3 bench/bench.py info
```

Heavy reads at 1, 4, 16 and 64 parallel sessions, each level running for at least 60 seconds. `--query cpu` (the default) is CPU-bound and light on memory. `--query spill` groups into 200,000 groups, and concurrent runs outgrow `memory_limit` and spill to disk. With `--replicas 2`, sessions are split evenly between the replicas, which all attach the same lake:

```bash
python3 bench/bench.py read --replicas 1
```

```bash
python3 bench/bench.py up --replicas 2 && python3 bench/bench.py read --replicas 2
```

Two concurrent writers, inserting and then updating, first into different tables and then into the same table. With two replicas each writer gets its own server. Failed commits are retried up to `--retries` times:

```bash
python3 bench/bench.py write --replicas 2
```

Open sessions on one server in steps of `--step`, up to `--max`, running a trivial query on all of them after each step. It stops at the first error. At about 10 MB per session, the client cap `BENCH_CLIENT_MEM` may set the ceiling before the server does:

```bash
python3 bench/bench.py sessions --step 32 --max 128
```

## The suite

TPC-H and the dashboard mix are the fixed suite: run them before and after a change, with the same settings, and compare the JSON.

Load TPC-H into `lake.tpch` at scale factor `--sf` (default 1, about 6 million `lineitem` rows). The Quack servers can't install extensions, so the client generates the data with DuckDB's `tpch` extension (downloaded into the client container) and pushes each table through the server in one statement:

```bash
python3 bench/bench.py tpch-load --sf 1
```

Run the 22 TPC-H queries on one session, one warm-up and then `--runs` timed runs each (default 20), reporting the median and p95 per query. With fewer than 20 runs it reports the slowest run (`max`) instead of p95:

```bash
python3 bench/bench.py tpch --runs 20
```

The dashboard mix needs the TPC-H tables. At each level of `--levels` (default 1, 8 and 32) that many sessions run short, selective queries for `--duration` seconds (default 30): point lookups of an order and a customer, one customer's orders by status, and small group-bys over the last one to four weeks of orders, with random keys and windows. It reports p50, p95 and p99 latency, throughput, and how long sessions took to open. This is the workload where per-query overhead (session setup, planning) dominates:

```bash
python3 bench/bench.py dashboard --levels 1,8,32
```

Each client container drives at most `--per-client` sessions (default 8), so one Python process's GIL doesn't cap throughput. Each client starts its clock once all its sessions are open: opening a session takes seconds, longer when many open at once.

## Results

`read`, `tpch` and `dashboard` write one JSON file per run to `bench/results/<mode>-<UTC time>.json` (gitignored), or to `--out`. Each holds:

| Field | Meaning |
|---|---|
| `mode`, `timestamp` | What ran, and when (UTC). |
| `commit`, `dirty` | `HEAD` (or `GITHUB_SHA`), and whether the checkout had uncommitted changes. |
| `server` | What replica 1 reports it runs with: `version`, `threads`, `memory_limit`, every setting whose name contains `cache`, and the number of replicas running. |
| `requested` | What the run asked for: `replicas`, `quack_cpus`, `quack_memory_limit`, `quack_mem_cap`, `client_mem`, and the CPUs Docker has. |
| `params` | The mode's options, such as `runs` or `duration`. |
| `results` | `tpch`: per query, `median_s`, `p95_s` (or `max_s` under 20 runs), `warmup_s` and every timed run. `dashboard` and `read`: per level, query and error counts, `p50_s`, `p95_s`, `p99_s`, `per_second`; `dashboard` adds the same per query kind (`by_query`) and session open times. |

The [Bench workflow](../.github/workflows/bench.yml) runs a small version nightly and on demand (TPC-H SF 0.1, dashboard at 1 and 8 sessions, on a shared runner) and uploads the JSON as the artifact `bench-<commit>`. Shared runners are noisy: compare runs against each other, not against numbers from another machine.

## Stop

Stop the stack and delete its volumes:

```bash
python3 bench/bench.py down
```

## Notes

- Replicas on one Docker host share its CPUs. Without a `QUACK_CPUS` quota, two replicas measure contention on one machine, not scale-out.
- Measured numbers are not kept in the repository.
- Clients set `ca_cert_file` with `SET GLOBAL`, as the gateway does. A session-level `SET` reaches only the first HTTP connection, so an upload past one row group or a large result fails TLS verification.
- `read` reports `median_s` interpolated, as it did before the suite was added; `p95_s` and `p99_s` are nearest-rank.
