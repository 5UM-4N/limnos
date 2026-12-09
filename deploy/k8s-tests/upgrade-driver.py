"""Phase 5 test driver: dbt runs that last through a rolling upgrade (upgrade.sh), load the workers
(autoscale.sh, with CPU=1) or run beside a query load (pgbouncer.sh). Run in a pod from the
worker-smoke image, with PG_DSN set.

It serves examples/shop over git with one more model that takes SLOW_SECONDS: a SQL sleep, which runs through
the gateway, or with CPU=1 a Python model keeping the worker's CPU busy, which needs worker.directAttach. It queues RUNS runs of it, each as its own project and schema, under a service account allowed to build them.
Then it waits for them, prints one line per run and exits with the number that didn't succeed.
"""
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import psycopg

RUNS = int(os.environ.get("RUNS", "6"))
SLOW = int(os.environ.get("SLOW_SECONDS", "60"))
CPU = os.environ.get("CPU") == "1"


def git(repo, *args):
    subprocess.run(["git", "-c", "user.name=exit-test", "-c", "user.email=exit-test@localhost", *args],
                   cwd=repo, check=True, capture_output=True)


base = Path(tempfile.mkdtemp())
repo = base / "shop"
shutil.copytree("/examples/shop", repo)
# A long build step, so the run spans the upgrade or keeps the worker busy.
if CPU:
    (repo / "models" / "slow.py").write_text(f"""
def model(dbt, session):
    import time
    end = time.time() + {SLOW}
    while time.time() < end: pass
    return session.sql("select 1 as done")
""")
else:
    (repo / "models" / "slow.sql").write_text(  # a table: a view's SELECT, and so its sleep, never runs
        f"{{{{ config(materialized='table') }}}}\nselect coalesce(sleep_ms({SLOW * 1000})::int, 1) as done\n")
git(repo, "init", "-q", "-b", "main")
git(repo, "add", "-A")
git(repo, "commit", "-qm", "sample with a slow model")
subprocess.Popen(["git", "daemon", "--export-all", "--reuseaddr", f"--base-path={base}", str(base)])
url = f"git://{socket.gethostbyname(socket.gethostname())}/shop"

conn = psycopg.connect(os.environ["PG_DSN"], autocommit=True)
# Run SQL: runs go through the gateway as the service account.
conn.execute("INSERT INTO control.roles (name, label, permissions) VALUES ('exit_test', 'Upgrade exit test', '{sql.run}') "
             "ON CONFLICT (name) DO UPDATE SET permissions = EXCLUDED.permissions")
uid = conn.execute("INSERT INTO control.users (username, password_hash, must_change_password, kind) "
                   "VALUES ('exit-test', '!', false, 'service') ON CONFLICT (username) DO UPDATE SET kind = 'service' "
                   "RETURNING id").fetchone()[0]
conn.execute("INSERT INTO control.user_roles VALUES (%s, 'exit_test') ON CONFLICT DO NOTHING", [uid])
# A project and schema per run: runs of one project into one schema at once conflict in dbt itself.
ids = []
for n in range(1, RUNS + 1):
    conn.execute("INSERT INTO control.data_grants (role, schema_name, privilege) VALUES ('exit_test', %s, 'write') "
                 "ON CONFLICT DO NOTHING", [f"exit_test_{n}"])
    project = conn.execute(
        "INSERT INTO control.projects (name, git_url, git_ref, target_schema, service_user_id) "
        "VALUES (%s, %s, 'main', %s, %s) ON CONFLICT (name) DO UPDATE SET git_url = EXCLUDED.git_url RETURNING id",
        [f"exit-test-{n}", url, f"exit_test_{n}", uid]).fetchone()[0]
    ids.append(conn.execute("INSERT INTO control.runs (project_id) VALUES (%s) RETURNING id", [project]).fetchone()[0])
print(f"queued runs {ids[0]}..{ids[-1]}", flush=True)

deadline = time.time() + 1800
while True:
    rows = conn.execute("SELECT id, status, worker, started_at, finished_at, log FROM control.runs "
                        "WHERE id = ANY(%s) ORDER BY id", [ids]).fetchall()
    if all(r[1] in ("success", "failed") for r in rows) or time.time() > deadline:
        break
    time.sleep(2)

bad = 0
for run_id, status, worker, started, finished, log in rows:
    if started and finished:
        print(f"run {run_id}: {status} on {worker} from {started:%H:%M:%S} to {finished:%H:%M:%S} "
              f"({(finished - started).total_seconds():.0f}s)", flush=True)
    else:
        print(f"run {run_id}: {status}", flush=True)
    if status != "success":
        bad += 1
        print((log or "")[-1500:], flush=True)
sys.exit(bad)
