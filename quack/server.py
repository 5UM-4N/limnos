"""Quack server: attach the lake, require a token, start serving, then lock the configuration."""
import os
import signal
import time

import duckdb

env = os.environ
bucket = env["LAKE_BUCKET"]


def q(value: str) -> str:
    """Quote a value as a SQL string literal."""
    return "'" + value.replace("'", "''") + "'"


con = duckdb.connect()
con.execute(f"SET memory_limit = {q(env.get('MEMORY_LIMIT', '1GB'))}")
con.execute("SET temp_directory = '/tmp/spill'")
con.execute("LOAD quack; LOAD ducklake; LOAD httpfs; LOAD postgres")

con.execute(
    f"CREATE SECRET lake_s3 (TYPE s3, KEY_ID {q(env['S3_ACCESS_KEY'])}, SECRET {q(env['S3_SECRET_KEY'])}, "
    f"ENDPOINT {q(env['S3_ENDPOINT'])}, URL_STYLE 'path', USE_SSL false, REGION 'us-east-1')"
)
con.execute(f"ATTACH {q('ducklake:postgres:' + env['PG_DSN'])} AS lake (DATA_PATH {q(f's3://{bucket}/data/')})")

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
