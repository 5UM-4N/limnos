"""Smoke tests for the gateway, run from a separate container like any SQL client:

    docker compose run --rm gateway-smoke

Each check prints PASS or FAIL. The exit code is the number of failures.
"""
import os
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date

import adbc_driver_flightsql.dbapi as flightsql
from adbc_driver_flightsql import DatabaseOptions

URI = os.environ.get("GATEWAY_URI", "grpc://gateway:31337")
TOKEN = os.environ["GATEWAY_ADMIN_TOKEN"]
failures = 0


def connect(token=TOKEN):
    kwargs = {DatabaseOptions.AUTHORIZATION_HEADER.value: f"Bearer {token}"} if token else {}
    return flightsql.connect(URI, db_kwargs=kwargs)


def query(sql, params=None, token=TOKEN):
    """Run sql; with params it goes through a Flight SQL prepared statement."""
    with connect(token) as conn, conn.cursor() as cur:
        cur.execute(sql, params)
        return cur.fetch_arrow_table()


def update_many(sql, rows):
    """Run a prepared update once per row of parameters; returns the rows affected."""
    with connect() as conn, conn.cursor() as cur:
        cur.executemany(sql, rows)
        return cur.rowcount


def reuse(sql, *param_sets):
    """Run one prepared statement several times on one cursor, with new parameters each time."""
    with connect() as conn, conn.cursor() as cur:
        out = []
        for params in param_sets:
            cur.execute(sql, params)
            out += cur.fetch_arrow_table().column(0).to_pylist()
        return out


def schema(sql):
    with connect() as conn, conn.cursor() as cur:
        cur.adbc_prepare(sql)
        return {f.name: str(f.type) for f in cur.adbc_execute_schema(sql)}


def check(label, fn, refused_with=None):
    """Run fn. Pass if it succeeds, or, when refused_with is set, if it fails with that text."""
    global failures
    try:
        detail, ok = repr(fn())[:80], refused_with is None
    except Exception as e:  # any refusal is reported, not raised
        detail = " ".join(str(e).split())[:120]
        ok = refused_with is not None and refused_with.lower() in detail.lower()
    failures += not ok
    print(f"{'PASS' if ok else 'FAIL'}  {label}: {detail}")


def expect(got, want):
    assert got == want, f"expected {want}, got {got}"
    return got


print("Expected to work:")
check("simple query", lambda: expect(query("SELECT 42 AS answer").to_pylist(), [{"answer": 42}]))
check("query runs on the locked-down Quack server",
      lambda: expect(query("SELECT current_setting('enable_external_access')::VARCHAR AS v").column("v").to_pylist(), ["false"]))
check("write to the lake through the gateway",
      lambda: query("CREATE OR REPLACE TABLE lake.main.gateway_smoke AS SELECT range AS id FROM range(100)"))
check("read it back", lambda: expect(query("SELECT count(*) AS n FROM lake.main.gateway_smoke").column("n").to_pylist(), [100]))
check("stream a million rows", lambda: expect(query("SELECT range AS id FROM range(1000000)").num_rows, 1_000_000))
check("ten queries in a row on pooled connections", lambda: expect([query("SELECT 1 AS x").num_rows for _ in range(10)], [1] * 10))

print("Prepared statements with parameters:")
TRICKY = "it's a \\ \"quoted\" ? $1 -- /* string"
INJECTION = "x'); DROP TABLE lake.main.gateway_params; --"
check("parameterized query", lambda: expect(query("SELECT ? + 1 AS n, ? AS s", (41, "x")).to_pylist(), [{"n": 42, "s": "x"}]))
check("placeholders inside strings and comments are left alone",
      lambda: expect(query("SELECT '?' AS q, $1 AS v /* $1 ? */ -- ?\n", (7,)).to_pylist(), [{"q": "?", "v": 7}]))
check("string with quotes and backslashes comes back unchanged", lambda: expect(query("SELECT ? AS s", (TRICKY,)).column("s").to_pylist(), [TRICKY]))
check("create a table for parameterized writes",
      lambda: query("CREATE OR REPLACE TABLE lake.main.gateway_params (id BIGINT, name VARCHAR, born DATE)"))
check("parameterized update, three rows",
      lambda: expect(update_many("INSERT INTO lake.main.gateway_params VALUES (?, ?, ?)",
                                 [(1, "O'Brien", date(1990, 1, 2)), (2, None, None), (3, INJECTION, date(2024, 2, 29))]), 3))
check("injection attempt was stored as a plain value", lambda: expect(
      query("SELECT id, name, born FROM lake.main.gateway_params ORDER BY id").to_pylist(),
      [{"id": 1, "name": "O'Brien", "born": date(1990, 1, 2)}, {"id": 2, "name": None, "born": None},
       {"id": 3, "name": INJECTION, "born": date(2024, 2, 29)}]))
check("injection attempt in a filter matches nothing",
      lambda: expect(query("SELECT count(*) AS n FROM lake.main.gateway_params WHERE name = ?", ("' OR '1'='1",)).column("n").to_pylist(), [0]))
check("NULL parameter", lambda: expect(query("SELECT ? IS NULL AS is_null", (None,)).column("is_null").to_pylist(), [True]))
check("date parameter",
      lambda: expect(query("SELECT id FROM lake.main.gateway_params WHERE born = ?", (date(2024, 2, 29),)).column("id").to_pylist(), [3]))
check("parameterized update through execute", lambda: expect(
      (query("UPDATE lake.main.gateway_params SET name = ? WHERE id = ?", ("renamed", 2)),
       query("SELECT name FROM lake.main.gateway_params WHERE id = 2").column("name").to_pylist())[1], ["renamed"]))
check("one prepared statement run again with new parameters", lambda: expect(reuse("SELECT ? * 2 AS v", (1,), (2,), (3,)), [2, 4, 6]))
check("schema of a prepared statement", lambda: expect(schema("SELECT 42 AS answer, ?::DATE AS d"), {"answer": "int32", "d": "date32[day]"}))
check("32 parameterized queries at once all succeed by queueing", lambda: expect(
      list(ThreadPoolExecutor(32).map(lambda _: query(
          "SELECT count(*) AS n FROM (SELECT range % 100000 AS k FROM range(?) GROUP BY k)", (2_000_000,)).column("n")[0].as_py(), range(32))),
      [100000] * 32))



def browse(fn, token=TOKEN):
    """Call one of ADBC's catalog browsing calls (Flight SQL GetCatalogs, GetDbSchemas, GetTables, GetTableTypes)."""
    with connect(token) as conn:
        return fn(conn)


check("GetObjects finds a lake table", lambda: expect(browse(lambda c: [
      (cat["catalog_name"], s["db_schema_name"], t["table_name"], [col["column_name"] for col in t["table_columns"]])
      for cat in c.adbc_get_objects(depth="all", catalog_filter="lake", db_schema_filter="main",
                                    table_name_filter="gateway_par%").read_all().to_pylist()
      for s in cat["catalog_db_schemas"] for t in s["db_schema_tables"]]),
      [("lake", "main", "gateway_params", ["id", "name", "born"])]))
check("GetTableSchema", lambda: expect(browse(lambda c: str(c.adbc_get_table_schema(
      "gateway_params", catalog_filter="lake", db_schema_filter="main").field("born").type)), "date32[day]"))
check("GetTableTypes", lambda: expect(browse(lambda c: c.adbc_get_table_types()), ["BASE TABLE", "VIEW"]))

print("Expected to be refused:")
check("browsing with a wrong token", lambda: browse(lambda c: c.adbc_get_objects(depth="catalogs").read_all(), token="wrong-token"),
      refused_with="unauthenticated")
check("server lockdown still applies", lambda: query("SELECT * FROM read_csv('/etc/hostname')"), refused_with="permission")
check("wrong token", lambda: query("SELECT 1", token="wrong-token"), refused_with="unauthenticated")
check("no token", lambda: query("SELECT 1", token=None), refused_with="unauthenticated")
check("too few parameters", lambda: query("SELECT ? AS a, ? AS b", (1,)), refused_with="takes 2 parameter(s) but 1 were bound")

print(f"\n{failures} failure(s)")
sys.exit(failures)
