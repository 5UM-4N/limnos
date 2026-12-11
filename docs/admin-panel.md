# Control plane and admin panel

The control plane (`control/`, Python with FastAPI) serves the admin panel at <https://localhost:8443>, through the edge: server-rendered pages with no front-end build. It also holds the user and role store and the scheduler. Your browser warns about the development certificate unless you trust `deploy/compose/ca.pem`.

Sign in as `admin` with the password `make up` printed on first run (`CONTROL_ADMIN_PASSWORD` in `.env`), or, if that is empty, with the one-time password printed in `docker compose logs control`. Either way you choose your own password at first sign-in. On Kubernetes, read it from the chart's Secret; see [Kubernetes](kubernetes.md#reaching-the-edge).

## Pages

- **Overview:** the Quack server's health and DuckDB version, read through the gateway, and each project's latest run, failures first.
- **Workers:** a live view of what runs SQL and dbt.
  - The Quack servers, the workers that run statements: whether each is up or out of rotation, the statements it is running and its slots in use across all gateways, its memory in use and spilled to disk, and the gateways that attach it.
  - The gateways, the coordinators in front of them: their Quack servers, query slots in use, statements waiting for a slot, and statements finished since each started.
  - The statements running now, with who sent each, on which Quack server and through which gateway, for how long and how many rows it has sent, and a button to kill each. You see and kill your own statements; a platform admin sees and kills everyone's, and every kill is in the audit log. See [Live statements and kills](gateway.md#live-statements-and-kills) for how this works.
  - The dbt workers, whether each is up and the run it is on.

  The page reloads every five seconds until you pause it.
- **Projects and runs:** add projects (today only dbt projects: Git URL, ref, target schema), run them now, schedule them with cron expressions (UTC), and read each run's full log and per-model results. Failed runs can be retried. The scheduler runs inside the control plane and queues runs in the same `control.runs` table the workers claim from.
- **Lake:** schemas, tables and views, and the snapshots that changed each table, read through the gateway with its admin token.
- **Connectors, Tables and Catalog:** databases and buckets outside the lake. See [Connectors](connectors.md).
- **Users and audit log:** local accounts with built-in roles (Platform admin, Security admin, Data engineer, Analyst, Viewer) and each user's effective permissions. Passwords and session tokens are stored only as hashes. Only a platform admin can grant or change platform admins, and the last platform admin can't be removed, disabled or demoted. Every change to users, roles, grants, tokens, projects, schedules, runs and connectors is written to the audit log with who made it.
- **Roles and SQL tokens:** custom roles and data grants, and personal tokens for SQL clients. See [Security and access control](security.md).
- **Queries:** the statement log; see [Security and access control](security.md#how-the-gateway-enforces-grants).
- **Connect:** client setups for Python, dbt and JDBC tools; see [Connecting a client](security.md#connecting-a-client).
- **Single sign-on (optional):** people can sign in through an OpenID Connect provider, beside local sign-in. See [below](#single-sign-on).

## The API

Each page is also the API: send `Accept: application/json` to get JSON, and post changes as form fields. Permissions are checked the same way for both.

## Single sign-on

Set these on the control plane (in the Helm chart, `control.oidc`):

| Variable | Meaning |
| --- | --- |
| `OIDC_ISSUER` | The provider's issuer URL; it must serve `/.well-known/openid-configuration`. Single sign-on is off while this is empty. |
| `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | The client registered with the provider, whose redirect URL is `https://<edge host>/login/sso/callback`. |
| `OIDC_ROLE_MAP` | Which roles each group gives, as `group=role` pairs: `data-team=analyst,ops=platform_admin`. |
| `OIDC_GROUPS_CLAIM` | The ID token claim that lists the person's groups (default `groups`). |
| `OIDC_SCOPES` | Scopes to ask for (default `openid profile email`). |
| `OIDC_LABEL` | How the sign-in page names the provider (default `single sign-on`). |

- The first sign-in creates an account named after the `preferred_username` claim (or the email address before the `@`), tied to the provider's subject. It has no password, so it can only sign in through the provider.
- Every sign-in sets the account's roles from the groups in the ID token (or, if the ID token has no groups claim, from the provider's userinfo endpoint), so changes made to them in the panel last only until the next sign-in.
- Someone whose groups map to no role is refused, and a disabled account stays disabled.
- If the name is already taken by another account, the sign-in is refused rather than linked to it.

Settings shows the provider and the mapping.

## Triggering runs from CI

A few routes also take a token instead of a session cookie, sent as `Authorization: Bearer <token>`:

- `POST /projects/{id}/run` queues a run;
- `GET /runs/{id}` returns its status and log;
- `GET /runs/{id}/artifacts/{name}` returns `manifest.json`, `run_results.json` or `run.log`.

Every other route refuses a token, so a leaked token can't manage users or projects.

The token can be a personal one from the **SQL tokens** page, which acts with its user's permissions, or a project's **CI token**, which someone who manages users makes on the projects page (`POST /projects/{id}/tokens` with `name` and optional `expires_minutes`). A CI token belongs to the project's service account. It acts with that account's roles, so give the account a role with *Run and retry projects* and *View* beside its write grants, and it reaches only its own project. The control plane reads the token on every request, so a revoked or expired token stops working at once. For example, from GitHub Actions or Airflow:

```bash
run=$(curl -fsS -X POST -H "Authorization: Bearer $LIMNOS_TOKEN" -H "Accept: application/json" https://lake.example.com/projects/3/run | jq .id)
until status=$(curl -fsS -H "Authorization: Bearer $LIMNOS_TOKEN" -H "Accept: application/json" https://lake.example.com/runs/$run | jq -r .run.status); [ "$status" = success ] || [ "$status" = failed ]; do sleep 10; done
[ "$status" = success ]
```

`make control-smoke` tests all of this; see [Testing](testing.md#control-plane-and-access-make-control-smoke).
