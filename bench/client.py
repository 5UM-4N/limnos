"""Benchmark client. bench.py runs it in its own container, connected to one Quack replica the way the
gateway connects (QUACK_URI, QUACK_CA_FILE). Each mode prints one JSON object on stdout.
Every session is its own client DuckDB instance holding one Quack connection.
"""
import argparse
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import duckdb

TOKEN = os.environ["QUACK_TOKEN"]
URI = os.environ.get("QUACK_URI", "quack:localhost")
CA = os.environ.get("QUACK_CA_FILE")  # set when the server speaks TLS
TABLE = "lake.main.bench_events"
QUERIES = {
    # CPU-bound: an md5 per row into 5000 groups. Little memory, so it measures cores.
    "cpu": f"SELECT s, count(*) AS n, sum(v * w) AS sv, max(md5(id::VARCHAR || s)) AS mx "
           f"FROM {TABLE} GROUP BY s ORDER BY sv DESC LIMIT 10",
    # Memory-bound: 200000 groups. Concurrent runs outgrow memory_limit and spill to temp_directory.
    "spill": f"SELECT k % 200000 AS g, count(*) AS n, sum(v) AS sv, avg(w) AS aw, max(s) AS ms "
             f"FROM {TABLE} GROUP BY g ORDER BY sv DESC LIMIT 10",
}


def quote(value):
    return "'" + value.replace("'", "''") + "'"


def session():
    con = duckdb.connect(config={"threads": 1})  # the client only receives results
    if CA:
        con.execute(f"SET ca_cert_file = {quote(CA)}")
    con.execute(f"ATTACH {quote(URI)} AS s (TOKEN {quote(TOKEN)})")
    con.execute("CONNECT s")
    return con


def first_line(e):
    return str(e).strip().splitlines()[0][:200]


def info(_):
    con = session()
    threads, mem, version = con.execute(
        "SELECT current_setting('threads'), current_setting('memory_limit'), version()").fetchone()
    rows = con.execute(f"SELECT count(*) FROM {TABLE}").fetchone()[0]
    files, size = con.execute(
        "SELECT count(*), sum(data_file_size_bytes) FROM ducklake_list_files('lake', 'bench_events')").fetchone()
    return dict(threads=threads, memory_limit=mem, version=version, rows=rows, files=files, bytes=int(size))


def sql(args):
    session().execute(args.sql)
    return {"ok": True}


def wait_until(t):
    time.sleep(max(0.0, t - time.time()))


def read(args):
    """Each session repeats one query from start_at until duration has passed. Returns raw timings."""
    cons = [session() for _ in range(args.sessions)]  # connect before the clock starts
    out, lock = [], threading.Lock()

    def worker(con):
        wait_until(args.start_at)
        while True:
            t0 = time.time()
            try:
                con.execute(QUERIES[args.query]).fetchall()
                err = None
            except Exception as e:
                err = first_line(e)
            t1 = time.time()
            with lock:
                out.append((t0, t1 - t0, err))
            if err or t1 >= args.start_at + args.duration:
                return

    threads = [threading.Thread(target=worker, args=(c,)) for c in cons]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    return {"queries": out}


def write(args):
    """Commit args.commits statements to one table, retrying failed commits up to args.retries times."""
    con = session()
    wait_until(args.start_at)
    commits, attempts, errors, failed, latencies = 0, 0, {}, 0, []
    for i in range(args.commits):
        if args.op == "insert":
            stmt = (f"INSERT INTO lake.main.{args.table} "
                    f"SELECT {args.writer} AS writer, {i} AS batch, range AS id, random() AS v FROM range(10000)")
        else:  # every writer updates the same rows, so same-table updates must collide
            stmt = f"UPDATE lake.main.{args.table} SET v = v + 1 WHERE id % 10 = {i % 10}"
        t0 = time.time()
        for _ in range(args.retries + 1):
            attempts += 1
            try:
                con.execute(stmt)
                commits += 1
                break
            except Exception as e:
                msg = first_line(e)
                errors[msg] = errors.get(msg, 0) + 1
        else:
            failed += 1
        latencies.append(time.time() - t0)
    return dict(commits=commits, attempts=attempts, failed=failed, errors=errors, latencies=latencies)


def sessions(args):
    """Open sessions in steps and run a trivial query on all of them at once after each step."""
    held, steps = [], []
    pool = ThreadPoolExecutor(max_workers=64)
    while len(held) < args.max:
        t0 = time.time()
        opened = list(pool.map(lambda _: attempt(session), range(min(args.step, args.max - len(held)))))
        held += [c for c in opened if not isinstance(c, str)]
        open_errors = [c for c in opened if isinstance(c, str)]
        results = list(pool.map(lambda c: attempt(lambda: c.execute("SELECT 42").fetchone()), held))
        query_errors = [r for r in results if isinstance(r, str)]
        steps.append(dict(sessions=len(held), open_errors=len(open_errors), query_errors=len(query_errors),
                          seconds=round(time.time() - t0, 2), first_error=(open_errors + query_errors or [None])[0],
                          client_rss_mb=rss_mb()))
        if open_errors or query_errors:
            break
    return {"steps": steps}


def attempt(fn):
    """Return fn()'s result, or the first line of its error as a string."""
    try:
        return fn()
    except Exception as e:
        return first_line(e)


def rss_mb():
    with open("/proc/self/status") as f:
        return next(int(line.split()[1]) // 1024 for line in f if line.startswith("VmRSS"))


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["info", "sql", "read", "write", "sessions"])
    p.add_argument("--sql")
    p.add_argument("--query", choices=list(QUERIES), default="cpu")
    p.add_argument("--sessions", type=int, default=1)
    p.add_argument("--duration", type=float, default=60)
    p.add_argument("--start-at", type=float, default=0)
    p.add_argument("--table")
    p.add_argument("--op", choices=["insert", "update"], default="insert")
    p.add_argument("--writer", type=int, default=1)
    p.add_argument("--commits", type=int, default=20)
    p.add_argument("--retries", type=int, default=10)
    p.add_argument("--step", type=int, default=64)
    p.add_argument("--max", type=int, default=1024)
    a = p.parse_args()
    print(json.dumps(globals()[a.mode](a)))
