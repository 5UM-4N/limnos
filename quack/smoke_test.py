"""Smoke tests for the Quack server. Run inside the quack container:

    docker compose exec quack python smoke_test.py

Each check prints PASS or FAIL. The exit code is the number of failures.
"""
import json
import os
import sys

import duckdb

TOKEN = os.environ["QUACK_TOKEN"]
BUCKET = os.environ["LAKE_BUCKET"]
URI = os.environ.get("QUACK_URI", "quack:localhost")
CA = os.environ.get("QUACK_CA_FILE")  # set when the server speaks TLS
failures = 0


def check(label, fn, refused_with=None):
    """Run fn. Pass if it succeeds, or, when refused_with is set, if it fails with that text."""
    global failures
    try:
        detail, ok = repr(fn())[:80], refused_with is None
    except Exception as e:  # any refusal is reported, not raised
        detail = str(e).splitlines()[0][:110]
        ok = refused_with is not None and refused_with.lower() in detail.lower()
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")


def quote(value):
    """Quote a value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def expect(got, want):
    assert got == want, f"expected {want}, got {got}"
    return got


def planned_tables(plan_json):
    """List catalog.schema.table names that json_serialize_plan reports."""
    names = []

    def walk(node):
        if isinstance(node, dict):
            path = node.get("qualified_name", {}).get("path") if isinstance(node.get("qualified_name"), dict) else None
            if path:
                names.append(".".join(path))
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(json.loads(plan_json))
    assert "lake.main.smoke" in names, f"lake.main.smoke not in {names}"
    return names


def client():
    c = duckdb.connect()
    if CA:
        c.execute(f"SET ca_cert_file = {quote(CA)}")
    return c


con = client()
con.execute(f"ATTACH {quote(URI)} AS s (TOKEN {quote(TOKEN)})")
con.execute("CONNECT s")


def run(sql, *params):
    return con.execute(sql, list(params) if params else None).fetchall()


print("Expected to work:")
check("write to the lake (S3 data, PostgreSQL catalog)",
      lambda: run("CREATE OR REPLACE TABLE lake.main.smoke AS SELECT range AS id FROM range(1000)"))
check("read it back", lambda: expect(run("SELECT count(*) FROM lake.main.smoke"), [(1000,)]))
# Quack refuses bound parameters while CONNECT-ed, so statements are passed as quoted literals.
AWKWARD = "SELECT 'it''s', id FROM lake.main.smoke WHERE id < 2"
check("plan a statement passed as a quoted literal",
      lambda: planned_tables(run(f"SELECT json_serialize_plan({quote(AWKWARD)})::VARCHAR")[0][0]))
check("spill to disk under the memory limit",
      lambda: expect(run("SELECT count(*) FROM (SELECT * FROM range(60000000) t(x) ORDER BY x DESC)"), [(60000000,)]))

print("Expected to be refused:")
for label, sql, reason in [
    ("read a local file", "SELECT * FROM read_csv('/etc/hostname')", "permission"),
    ("read a URL", "SELECT * FROM read_csv('https://example.com/a.csv')", "permission"),
    ("read outside the lake bucket", f"SELECT * FROM read_parquet('s3://not-{BUCKET}/x.parquet')", "permission"),
    ("copy to a local file", "COPY (SELECT 1) TO '/tmp/leak.csv'", "permission"),
    ("attach another database", "ATTACH '/tmp/other.duckdb' AS other", "permission"),
    ("install an extension", "INSTALL spatial", "permission"),
    ("change a setting", "SET enable_external_access = true", "configuration"),
]:
    check(label, lambda sql=sql: run(sql), refused_with=reason)
# A Quack limit in DuckDB 2.0.1. If this starts passing through, the gateway can forward parameters.
check("bound parameters while CONNECT-ed", lambda: run("SELECT ? + 1", 41), refused_with="DISCONNECT first")
check("connect with a wrong token",
      lambda: client().execute(f"ATTACH {quote(URI)} AS bad (TOKEN 'wrong-token')"),
      refused_with="authentication failed")

print(f"\n{failures} failure(s)")
sys.exit(failures)
