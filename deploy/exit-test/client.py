"""Timed install test client: a Python ADBC client writes and reads the lake through the edge over TLS.

    GATEWAY_TOKEN=... python client.py grpc+tls://localhost:8443 ca.pem
"""
import os
import sys
import time

import adbc_driver_flightsql.dbapi as flightsql
from adbc_driver_flightsql import DatabaseOptions

uri, ca_file = sys.argv[1], sys.argv[2]
with open(ca_file) as f:
    kwargs = {
        DatabaseOptions.AUTHORIZATION_HEADER.value: f"Bearer {os.environ['GATEWAY_TOKEN']}",
        DatabaseOptions.TLS_ROOT_CERTS.value: f.read(),
    }

deadline = time.monotonic() + 120
while True:  # the edge or the gateway may still be starting
    try:
        with flightsql.connect(uri, autocommit=True, db_kwargs=kwargs) as conn, conn.cursor() as cur:
            cur.execute("CREATE OR REPLACE TABLE lake.main.exit_test AS SELECT 42 AS answer")
            cur.execute("SELECT answer FROM lake.main.exit_test")
            rows = cur.fetchall()
        break
    except Exception as e:
        if time.monotonic() > deadline:
            raise
        print(f"not yet: {str(e)[:120]}", flush=True)
        time.sleep(2)

assert rows == [(42,)], rows
print(f"query through the edge over TLS: {rows}")
