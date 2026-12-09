# Upgrading Drakehouse on Kubernetes

An upgrade has three steps: back up the catalog, try the new version on a shadow copy, then roll it out. The catalog is the risky part. It is the PostgreSQL database holding DuckLake's metadata and the control plane's tables. A new DuckDB or DuckLake version may migrate it, and that can't be undone. The lake's data files only ever get added, so a catalog backup from before the upgrade is enough to go back.

The examples use a release named `drakehouse` in namespace `drakehouse`, and the new chart version in `./drakehouse-<new>.tgz` or a checkout.

## 1. Back up the catalog

Take a fresh backup from the backup CronJob and note its name:

```bash
kubectl -n drakehouse create job --from=cronjob/drakehouse-backup pre-upgrade-backup
```

```bash
kubectl -n drakehouse wait --for=condition=complete job/pre-upgrade-backup --timeout 10m && kubectl -n drakehouse logs job/pre-upgrade-backup -c upload
```

The dump lands in the lake bucket under `backups/catalog/`. With a managed PostgreSQL, also take a provider snapshot: it restores faster than a dump.

## 2. Test the new version on a shadow copy

Install the new version as a second release in its own namespace. It gets its own catalog, restored from the backup, and reads the same bucket. Start it with nothing running, restore, then start it:

```bash
kubectl create namespace drakehouse-shadow
```

```bash
helm install drakehouse ./drakehouse-<new>.tgz -n drakehouse-shadow -f shadow-values.yaml \
  --set quack.replicas=0,gateway.replicas=0,worker.autoscaling.enabled=false,worker.replicas=0,control.replicas=0 --wait
```

`shadow-values.yaml` is your production values with one change: `postgresql` points at an empty database of its own. Use a scratch database on your PostgreSQL server, or `postgresql.enabled: true` for a bundled one. Keep `s3` and its keys, so the shadow finds the backup and the lake files.

```bash
kubectl -n drakehouse-shadow create job --from=cronjob/drakehouse-restore restore-copy && kubectl -n drakehouse-shadow wait --for=condition=complete job/restore-copy --timeout 10m
```

```bash
helm upgrade drakehouse ./drakehouse-<new>.tgz -n drakehouse-shadow --reuse-values \
  --set quack.replicas=1,gateway.replicas=1,worker.replicas=1,control.replicas=1 --wait
```

Then check it the way you use Drakehouse. Run your usual queries through its edge (`kubectl -n drakehouse-shadow port-forward svc/drakehouse-edge 9443:443`). Sign in to its admin panel and queue a dbt run. Run `helm test drakehouse -n drakehouse-shadow` if the test images are available.

Mind what the shadow shares with production:

- **It writes to the production bucket.** Tables it creates or changes add files under `data/`, which production's catalog never references. They are harmless, and DuckLake's orphan-file cleanup in production removes them.
- **Never run DuckLake maintenance in the shadow** (`ducklake_expire_snapshots`, `ducklake_cleanup_old_files`, compaction). Its catalog would delete files that production still reads. If your bucket supports it, give the shadow keys that can't delete.
- Its backup CronJob also writes to the production bucket, so delete the shadow when you are done:

```bash
helm uninstall drakehouse -n drakehouse-shadow && kubectl delete namespace drakehouse-shadow
```

`make kind-shadow-test` runs this whole step on kind, against a bundled bucket, and checks the result. It checks that the shadow reads production's tables, that its writes stay out of production's catalog, and that the control plane's users came across.

## 3. Roll out

```bash
helm upgrade drakehouse ./drakehouse-<new>.tgz -n drakehouse -f values.yaml --wait --timeout 1h
```

Every component rolls without stopping the service. `make kind-upgrade-test` tests this on kind: a patch upgrade while dbt runs are in progress.

- **dbt workers.** All new workers start first and take queued runs right away. Each old one stops claiming, finishes its current run and exits. The upgrade takes about as long as the longest run in progress, and no run fails. A project runs one run at a time, so its queued runs wait for its run on an old worker. How long an old worker may take is `worker.terminationGracePeriodSeconds`, 15 minutes by default. Set it above your longest dbt run: a run still going 10 seconds before it ends is cancelled and marked failed, with a log line saying so. Old workers from a chart that still has their pre-stop drain hook (`worker-drain.py`) hold queued runs back until they have finished, as before.
- **Gateways** are replaced one at a time, and the edge stops sending calls to a gateway that is going away. A query running on a stopping gateway still finishes.
- **Quack servers** are replaced one at a time. With one server per pool, as by default, queries fail for the half-minute the server takes to restart. Its gateways reconnect once it is back. Run two or more (`quack.replicas`) to keep serving.
- **The control plane and the edge** are Deployments with one replica by default, so the admin panel is briefly unavailable. Raise `control.replicas` and `edge.replicas` to avoid that.
- **PostgreSQL** (bundled) is only restarted when its own settings change. A chart version change alone doesn't touch it.

If the upgrade goes wrong, roll back with `helm rollback drakehouse -n drakehouse`. If the new version had already migrated the catalog, also restore the step 1 backup with the restore CronJob, as described in the README's backup section.

### From chart 0.1.0

Chart 0.2.0 labels Quack servers with their pool, and a StatefulSet's selector can't change. Delete the Quack StatefulSet before upgrading; it holds no data. The gateway turns from a Deployment into a StatefulSet; Helm handles that itself.

```bash
kubectl -n drakehouse delete statefulset drakehouse-quack
```

0.2.0 also makes an external PostgreSQL and bucket the default. A release that used the bundled ones must keep them: add `-f values-trial.yaml`, or set `postgresql.enabled=true,s3.enabled=true`.

### From chart 0.2.0

The next chart makes dbt optional. Nothing needs doing before the upgrade; what changes:

- **The control plane creates the queue tables** (`control.projects`, `control.runs`, `control.workers`), not the worker, and adds a `kind` column to projects (existing projects become `dbt`). New workers wait for that column, so queued runs wait until the new control plane has started. The control plane no longer waits for a worker.
- **`dbt.manage` is now `projects.manage`** (*Create projects and schedules*), and *Run and retry dbt jobs* is now *Run and retry projects*. The upgrade renames the permission in every role. For one release the control plane still reads `dbt.manage` as `projects.manage`, so a role saved by an old control plane pod during the rollout keeps working.
- **`worker.enabled`** (default `true`). Set it to `false` to run without dbt workers: no worker Deployment, autoscaler, network policy or `helm test` worker pod. Projects can still be added and runs queued, but nothing runs them, and Settings says no worker has started.
- **Connectors** (`connectors.manage`, which Platform admin carries). Their passwords and keys are encrypted with a new secret, `connector-key`, generated on upgrade and kept after (or set `secrets.connectorKey`). Back it up with the catalog. With Compose, run `make init` once to add `CONNECTOR_KEY` to an existing `deploy/compose/.env`; until then connectors can be saved only without secrets.
