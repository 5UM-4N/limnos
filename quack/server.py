"""Quack server: attach the lake, require a token, start serving, then lock the configuration."""
import base64
import hashlib
import json
import os
import signal
import time

import duckdb

env = os.environ
bucket = env["LAKE_BUCKET"]


def q(value: str) -> str:
    """Quote a value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


def conninfo_value(value: str) -> str:
    """Quote a value for a libpq connection string."""
    return "'" + value.replace("\\", "\\\\").replace("'", "\\'") + "'"


def ident(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def mount_connectors():
    """Mount each enabled PostgreSQL source connector as a catalog of its name, holding a view per table its login
    sees. PostgreSQL itself is attached read-only as <name>__pg, and each view reads it through postgres_query:
    the PostgreSQL scanner's plans can't be serialized, so the gateway couldn't check them against grants, while
    postgres_query plans name the catalog they read. Only here, at start: the configuration is locked below, so a
    connector or table added later needs the Quack servers restarted. Other connector types and destinations
    aren't mounted yet. A connector that can't be reached is skipped."""
    con.execute(f"ATTACH {q(env['PG_DSN'])} AS limnos_control (TYPE postgres, READ_ONLY)")
    try:
        rows = con.execute(
            "SELECT * FROM postgres_query('limnos_control', 'SELECT name, options::text, convert_from(secret, ''UTF8'') "
            "FROM control.connectors WHERE enabled AND type = ''postgres'' AND role = ''source'' ORDER BY name')").fetchall()
    except duckdb.Error:
        rows = []  # no control plane has created its tables yet
    finally:
        con.execute("DETACH limnos_control")
    key = env.get("CONNECTOR_KEY", "")
    box = None
    if key:
        from cryptography.fernet import Fernet
        box = Fernet(base64.urlsafe_b64encode(hashlib.sha256(key.encode()).digest()))  # as the control plane keys it
    for name, options, sealed in rows:
        try:
            o = json.loads(options)
            secret = json.loads(box.decrypt(sealed.encode())) if sealed and box else {}
            parts = {"host": o["host"], "port": o["port"], "dbname": o["database"], "user": o["user"],
                     "password": secret.get("password", "")}
            info = " ".join(f"{k}={conninfo_value(v)}" for k, v in parts.items() if v)
            schema = f", SCHEMA {q(o['schema'])}" if o.get("schema") else ""
            raw = name + "__pg"
            con.execute(f"ATTACH {q(info)} AS {ident(raw)} (TYPE postgres, READ_ONLY{schema})")
            tables = con.execute("SELECT * FROM (SELECT schema_name, table_name FROM duckdb_tables() WHERE database_name = ? "
                                 "UNION SELECT schema_name, view_name FROM duckdb_views() WHERE database_name = ?) "
                                 "WHERE schema_name NOT IN ('information_schema', 'pg_catalog') ORDER BY 1, 2",
                                 [raw, raw]).fetchall()
            con.execute(f"ATTACH ':memory:' AS {ident(name)}")
            for sch, table in tables:
                con.execute(f"CREATE SCHEMA IF NOT EXISTS {ident(name)}.{ident(sch)}")
                pg_sql = f"SELECT * FROM {ident(sch)}.{ident(table)}"
                con.execute(f"CREATE VIEW {ident(name)}.{ident(sch)}.{ident(table)} AS "
                            f"SELECT * FROM postgres_query({q(raw)}, {q(pg_sql)})")
            print(f"connector {name} mounted: {len(tables)} tables", flush=True)
        except Exception as e:  # the message names the host, never the password
            print(f"connector {name} not mounted: {type(e).__name__}: {str(e).splitlines()[0]}", flush=True)


con = duckdb.connect()
con.execute(f"SET memory_limit = {q(env.get('MEMORY_LIMIT', '1GB'))}")
con.execute("SET temp_directory = '/tmp/spill'")
con.execute("LOAD quack; LOAD ducklake; LOAD httpfs; LOAD postgres")

con.execute(
    f"CREATE SECRET lake_s3 (TYPE s3, KEY_ID {q(env['S3_ACCESS_KEY'])}, SECRET {q(env['S3_SECRET_KEY'])}, "
    f"ENDPOINT {q(env['S3_ENDPOINT'])}, URL_STYLE 'path', USE_SSL false, REGION 'us-east-1')"
)
con.execute(f"ATTACH {q('ducklake:postgres:' + env['PG_DSN'])} AS lake (DATA_PATH {q(f's3://{bucket}/data/')})")
mount_connectors()

# Only clients holding the service token may connect.
con.execute("CREATE TABLE tokens (t VARCHAR)")
con.execute("INSERT INTO tokens VALUES (?)", [env["QUACK_TOKEN"]])
con.execute(
    "CREATE MACRO check_token(sid, client_token, server_token) AS "
    "(EXISTS (SELECT 1 FROM tokens WHERE t = client_token))"
)
con.execute("SET GLOBAL quack_authentication_function = 'check_token'")
serve = f"{q(env.get('QUACK_LISTEN', 'quack:localhost'))}, token = {q(env['QUACK_TOKEN'])}"
if env.get("QUACK_TLS_CERT"):
    # Reachable from other containers over HTTPS. Without a certificate, Quack refuses a non-local address.
    serve += f", allow_other_hostname = true, ssl_cert_file = {q(env['QUACK_TLS_CERT'])}, ssl_key_file = {q(env['QUACK_TLS_KEY'])}"
con.execute(f"CALL quack_serve({serve})")

# The extensions installed at build time are the only ones it can ever load. Listing them is
# refused once file access is off, so they are recorded here for the admin panel's Settings page.
con.execute("CREATE TABLE extensions AS SELECT extension_name AS name, extension_version AS version, loaded "
            "FROM duckdb_extensions() WHERE installed")

# Lockdown. disabled_filesystems is left out on purpose: it also blocks the lake and spilling.
con.execute(f"SET allowed_directories = [{q(f's3://{bucket}/')}, '/tmp/spill/']")
con.execute("SET enable_external_access = false")
con.execute("SET autoinstall_known_extensions = false")
con.execute("SET autoload_known_extensions = false")
con.execute("SET allow_community_extensions = false")
con.execute("SET lock_configuration = true")

open("/tmp/ready", "w").close()
print("quack server ready", flush=True)
# As PID 1 in its container, the server would ignore SIGTERM and go on taking statements until the
# SIGKILL after the grace period (30 s on Kubernetes). Exit at once instead: statements running here
# fail either way, and the gateways send new ones to their other servers meanwhile.
signal.signal(signal.SIGTERM, lambda *_: os._exit(0))
while True:
    time.sleep(3600)
