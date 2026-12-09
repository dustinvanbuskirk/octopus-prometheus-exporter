# Octopus Deploy Prometheus exporter

A read-only exporter that polls the Octopus Deploy REST API and serves the
metrics behind the Octopus AI Assistant community dashboards on `/metrics`,
plus a Docker Compose stack with Prometheus, Alertmanager and Grafana and seven
ready-made Grafana dashboards.

This is a sample provided by Octopus Solutions Engineering. It is not an
officially supported Octopus product.

## Quick start

    cp .env.example .env        # then set OCTOPUS_URL, OCTOPUS_API_KEY and GRAFANA_ADMIN_PASSWORD
    chmod 600 .env
    docker compose up -d --build

The ports are published on 127.0.0.1 only, so the stack isn't reachable from
other machines. See [Running in production](#running-in-production) before
changing that.

| URL | What |
| --- | --- |
| http://localhost:9810/metrics | Exporter output |
| http://localhost:9090 | Prometheus (Status > Targets, Alerts) |
| http://localhost:9093 | Alertmanager |
| http://localhost:3000 | Grafana, folder "Octopus Deploy" |

Check the configuration and send a test alert:

    docker compose exec prometheus promtool check rules /etc/prometheus/octopus-alerts.yml
    docker compose exec alertmanager amtool check-config /etc/alertmanager/alertmanager.yml
    docker compose exec alertmanager amtool alert add alertname=OctopusTestAlert \
      severity=warning team=platform octopus_instance=local \
      --alertmanager.url=http://localhost:9093

Alertmanager doesn't send email until you set your SMTP server in
`alertmanager/alertmanager.yml` (the defaults are `example.com` placeholders),
or switch the receivers to a Teams webhook. Until then, alerts show in
Alertmanager at http://localhost:9093.

Stop it with `docker compose down` (add `-v` to delete stored data).

## Check the API key's permissions

If a dashboard is empty or a space is missing, check what the key can read:

    docker compose run --rm --build --entrypoint python3 octopus-exporter /app/check_permissions.py

Or without Docker (Python 3.10 or later, no packages needed):

    OCTOPUS_URL=https://octopus.example.com OCTOPUS_API_KEY=API-XXXX python3 check_permissions.py

It calls every endpoint the exporter uses, in every space, with GET requests
only, and never prints the key. For each call Octopus refuses, it shows the
metrics and dashboards that go empty, Octopus's own message and the
permission to grant. It exits 0 when everything is readable, 1 when something
is refused and 2 when the URL or key doesn't work.

The exporter only ever needs a read-only key, and it never works around a
missing permission. When Octopus refuses a call, the exporter leaves those
metrics empty, keeps collecting the rest, and logs a warning starting with
`ACTION NEEDED` that names the endpoint, the metrics affected and the read-only
permission to grant. Each warning repeats at most once an hour.

The two problems it finds most often:

- **Spaces are missing.** The exporter lists spaces with `/api/spaces/all`,
  which needs the system permission `SpaceView`. System permissions only apply
  on a team that's accessible in all spaces, so a service account that is only
  in space-scoped teams gets a short list. The exporter logs the spaces it's
  missing. To fix it, add the service account to a team that's accessible in
  all spaces, with the built-in **Read Only** role.
- **License data is refused.** License usage and status are instance-wide, so a
  role granted in a space can't unlock them. Add the service account to a team
  that's accessible in all spaces, with the built-in **Read Only** role, which
  is confirmed to read license data. Node and freeze data are instance-wide
  too; if Read Only can't read them, leave those metrics out.

In a space, the built-in **Space Viewer** role is read-only and holds every
view permission the exporter needs. The report also lists grants restricted to
some projects, environments or tenants: Octopus answers those calls, but
counts cover only what's in scope. Permission changes apply to the existing
key, so run the check again straight away to confirm.

## Files

| File | Purpose |
| --- | --- |
| `exporter.py`, `Dockerfile` | The exporter and its distroless image |
| `check_permissions.py` | Reports what the API key can't read, and the permission to grant |
| `requirements.in`, `requirements.txt` | Direct dependencies, and every dependency pinned with hashes |
| `docker-compose.yml`, `.env.example` | Local stack and its settings |
| `prometheus.yml`, `octopus-alerts.yml` | Scrape config and alert rules |
| `alertmanager/alertmanager.yml` | Alert routing: platform and licensing teams |
| `grafana/provisioning/` | Grafana data source and dashboard loader |
| `grafana/dashboards/*.json` | Seven dashboards; import them into any Grafana |
| `grafana/build_dashboards.py` | Regenerates the dashboard JSON after you change a panel |
| `dev/mock_octopus.py`, `dev/smoke_test.py` | Fake Octopus Server and a test that runs the exporter against it |
| `dev/docker-compose.mock.yml`, `dev/stack_test.sh` | The whole stack against the fake server, and its end-to-end test |
| `.github/workflows/build-and-scan.yml` | CI: tests, builds the image and scans it with Trivy |
| `.github/dependabot.yml`, `.trivyignore.yaml` | Weekly update proposals, and accepted scan findings |

## Settings

| Variable | Default | Purpose |
| --- | --- | --- |
| `OCTOPUS_URL` | required | Base URL of the Octopus Server |
| `OCTOPUS_API_KEY` | required | API key of a read-only service account |
| `OCTOPUS_API_KEY_FILE` | none | Read the key from this file instead, such as a Docker or Kubernetes secret |
| `POLL_INTERVAL_SECONDS` | 60 | Fast tier: tasks, queue, deployments, interventions |
| `INVENTORY_INTERVAL_SECONDS` | 600 | Inventory tier: projects, targets, workers, license, freezes |
| `LISTEN_PORT` | 9810 | Port that serves `/metrics` |
| `LISTEN_ADDRESS` | `0.0.0.0` | Address that serves `/metrics`; use `127.0.0.1` outside a container on a shared host |
| `METRICS_TLS_CERT_FILE`, `METRICS_TLS_KEY_FILE` | none | Serve `/metrics` over HTTPS with this certificate and key |
| `SPACE_FILTER` | `.*` | Regex of space names to include |
| `COMPLETED_TASK_LOOKBACK_MINUTES` | 15 | Completed tasks read on the first poll |
| `DEPLOYMENT_LOOKUP_TAKE` | 100 | Recent deployments and runbook runs read to label a finished task |
| `APPROVAL_SCAN_CAP` | 25 | Queued tasks checked for pending approvals each poll |
| `COMPLIANCE_LOOKBACK_DAYS` | 90 | Window for compliance-policy blocks |
| `ENABLE_TENANT_METRICS` | true | Per-tenant deployment counters |
| `ENABLE_RELEASE_VERSIONS` | true | Current release per project and environment |
| `ENABLE_DEFECT_SCAN` | true | Count releases with unresolved defects (one call per project) |
| `DEFECT_SCAN_MAX_PROJECTS` | 400 | Projects scanned for defects per space |
| `REQUEST_TIMEOUT_SECONDS` | 30 | Timeout for each API request |
| `VERIFY_TLS` | true | Set to false only for a self-signed test server |
| `REQUESTS_CA_BUNDLE` | none | PEM file of a private CA that signed the Octopus certificate; use this instead of `VERIFY_TLS=false` |

The Docker Compose stack also reads `GRAFANA_ADMIN_PASSWORD` (required) and
`BIND_ADDRESS` (default `127.0.0.1`) from `.env`.

## Running in production

The exporter has been through these checks, and CI repeats them on every
change and weekly:

- **Trivy image scan.** The build fails on any HIGH or CRITICAL vulnerability
  that has a fix, and on any secret in the image. Accepted exceptions are in
  `.trivyignore.yaml`, each with a reason and an expiry date.
- **Trivy repository scan** for misconfigurations and secrets, **bandit** for
  Python security issues and **pip-audit** for vulnerable dependencies.
- **Smoke and end-to-end tests**, including a check that the API key is never
  sent to another host.
- A CycloneDX **software bill of materials** for each build, attached to the
  workflow run.

How the exporter limits its own risk:

- **Read-only.** It only sends `GET` requests, so a read-only service account
  is enough (Step 1 of the setup guide).
- **The API key stays with Octopus.** It goes only in the `X-Octopus-ApiKey`
  header, is never logged, and isn't sent on a redirect: the exporter refuses
  redirects and tells you to set `OCTOPUS_URL` to the final address. It warns
  at start-up if the key would cross the network over plain `http://`.
- **Small image.** The runtime is distroless: Python and the pinned packages,
  with no shell, package manager or pip. It runs as user 65532, so Kubernetes
  can enforce `runAsNonRoot`. It writes nothing, so it runs with a read-only
  root filesystem and no Linux capabilities.
- **Pinned supply chain.** Base images are pinned by digest, Python packages
  by hash and GitHub Actions by commit SHA. Dependabot proposes updates weekly.

What you need to do:

1. **Store the API key as a secret.** Use `OCTOPUS_API_KEY_FILE` with a Docker
   or Kubernetes secret rather than a plain environment variable, which shows
   in `docker inspect`. Rotate the key on your normal schedule.
2. **Use `https://` for `OCTOPUS_URL`.** For a private CA, set
   `REQUESTS_CA_BUNDLE`; don't turn off `VERIFY_TLS`.
3. **Limit who can reach `/metrics`.** It has no authentication and shows
   project, environment, tenant and team names. Allow only Prometheus through
   a firewall or Kubernetes `NetworkPolicy`. Add HTTPS with
   `METRICS_TLS_CERT_FILE` and `METRICS_TLS_KEY_FILE` if the scrape crosses an
   untrusted network.
4. **Run in your own monitoring stack.** The Compose file is for local
   validation. Prometheus and Alertmanager have no sign-in of their own, so
   don't publish their ports beyond `127.0.0.1` without an authenticating
   reverse proxy.
5. **Build from a reviewed commit.** Build and scan the image in your own CI,
   or push it from this workflow to your registry, and deploy by digest.


## Contributing

Changes are welcome: new metrics, panels, alert rules or fixes for API
differences between Octopus versions. You don't need an Octopus Server to work
on the exporter. `dev/mock_octopus.py` answers every endpoint it calls.

### Set up

You need Python 3.10 or later; CI and the image use 3.13. Docker is needed
for the end-to-end test and the image scan.

    python3 -m venv .venv
    source .venv/bin/activate
    pip install --require-hashes -r requirements.txt

To add or upgrade a dependency, edit `requirements.in` and regenerate
`requirements.txt` with the command at the top of `requirements.in`.

### Run the exporter against the mock

    python3 dev/mock_octopus.py &
    OCTOPUS_URL=http://127.0.0.1:18080 OCTOPUS_API_KEY=API-TEST python3 exporter.py
    curl -s http://localhost:9810/metrics | grep ^octopus_

To run the whole stack against the mock, with nothing in `.env`:

    KEEP=1 dev/stack_test.sh

It uses ports 1xxxx, so it can run next to a real stack: Grafana is on
http://localhost:13000 (sign in as `admin` with password `mock-stack-only`) and
Prometheus on http://localhost:19090. Stop it with:

    OCTOPUS_URL=mock OCTOPUS_API_KEY=mock GRAFANA_ADMIN_PASSWORD=mock \
      docker compose -f docker-compose.yml -f dev/docker-compose.mock.yml down -v

### Add a metric

1. Define the `Gauge`, `Counter` or `Histogram` near the top of `exporter.py`,
   with the `octopus_` prefix and a help string that says what it counts.
2. Fill it in a `collect_*` function. Use the fast tier for anything that
   changes minute to minute and the inventory tier for everything else.
3. Add the data the new endpoint returns to `dev/mock_octopus.py`, so the smoke
   test can see a sample. If the metric only appears after a change between
   two polls, add it to `NEEDS_TWO_POLLS` in `dev/smoke_test.py` instead.
4. Add a panel in `grafana/build_dashboards.py` and run it to regenerate the
   JSON in `grafana/dashboards/`.
5. Add the metric to the metrics reference in the setup guide, with its labels
   and the endpoint it comes from.

### Rules the exporter follows

- **Read-only.** It only sends `GET` requests. Don't add calls that change
  anything in Octopus.
- **Bounded labels.** Don't label by machine, task, release or deployment ID,
  and don't combine tenant with project. Series counts grow with the
  customer's instance, not with time.
- **Optional features can be turned off.** Anything that makes one call per
  project, tenant or task gets an `ENABLE_*` or cap setting in `exporter.py`,
  `docker-compose.yml`, `.env.example` and the settings table above.
- **Missing permissions don't stop the poll.** For an endpoint the service
  account might not be able to read, catch `HTTPError`, call `advise(err)` and
  carry on. Don't work around a refusal with another endpoint or a broader
  permission: the key stays read-only, and the log tells the user what to grant.
  Add the endpoint's permission to `PERMISSION_HINTS` in `exporter.py`, and to
  `SYSTEM_CHECKS` or `SPACE_CHECKS` in `check_permissions.py` with the
  dashboards it feeds.

### Check your change

Run these before you open a pull request. The Build and scan workflow runs
them again, with the Trivy scans, on every pull request:

    python3 dev/smoke_test.py
    python3 grafana/build_dashboards.py && git diff --exit-code grafana/dashboards
    dev/stack_test.sh

The smoke test starts the mock and the exporter and fails if a metric family
has no samples, a known value is wrong or the API key follows a redirect. It
also runs `check_permissions.py` against the mock as a key with too few
permissions (`MOCK_DENY` and `MOCK_SPACE_MEMBER_ONLY` in `dev/mock_octopus.py`). The
second command fails if the committed dashboard JSON doesn't match the
generator. The stack test checks that Prometheus scrapes the exporter, the
alert rules and routing load, all seven dashboards load and every panel query
runs, and a test alert arrives. If you can, also run the exporter against a
real Octopus Server and say which version you tested in the pull request.

If Trivy flags something you can't fix yet, add it to `.trivyignore.yaml` with
a statement saying why it's safe and an `expired_at` date no more than a few
months away.

Never commit `.env`. It holds your API key, and `.gitignore` already excludes
it.
