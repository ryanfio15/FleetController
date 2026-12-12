# FleetController

**Live monitoring for a small fleet of vehicles.** FleetController takes the
diagnostic data a car already produces — engine temperature, speed, battery
voltage, fault codes — streams it off the vehicle in near real time, stores it
in a time-series database, and raises early warnings when something looks wrong:
an engine running hot, a battery that is not charging properly, or a trouble
code the driver has not noticed yet.

Ryan Fioravanti · CSC478 · [Technical plan](docs/TECHNICAL_PLAN.md)

> **If you are an AI agent:** read [`CLAUDE.md`](CLAUDE.md) **before** doing
> anything else. It contains mandatory operating rules for this repository and
> they apply to every task, however small.

---

## Table of contents

- [What this project actually does](#what-this-project-actually-does)
- [How the pipeline works](#how-the-pipeline-works)
- [Project status](#project-status)
- [Quick start](#quick-start-docker-compose)
- [What you will see](#what-you-will-see)
- [The command reference](#the-command-reference)
- [Demonstrations you can run](#demonstrations-you-can-run)
- [Configuration](#configuration)
- [Repository layout](#repository-layout)
- [Running on Kubernetes](#running-on-kubernetes)
- [Running on FABRIC](#running-on-fabric)
- [Running the tests](#running-the-tests)
- [Design decisions worth understanding](#design-decisions-worth-understanding)
- [Known limitations](#known-limitations)
- [Troubleshooting](#troubleshooting)
- [Where to read next](#where-to-read-next)

---

## What this project actually does

Every car built since roughly 1996 has a standardised diagnostic port, called
**OBD-II** (On-Board Diagnostics, version 2). Plug a reader into it and the car
will tell you, on request, things like its current engine speed and coolant
temperature. Each of those values is identified by a **PID** (Parameter ID) — a
short code such as `0x05` for coolant temperature.

FleetController does four things with that data:

1. **Collects it.** A client on the vehicle samples a set of PIDs once a second
   and sends them in small batches over the network. Real hardware does not
   exist yet, so a simulator (`services/vehicle-sim/`) stands in for it,
   producing physically plausible drive cycles rather than random numbers.
2. **Ingests it safely.** A single HTTP endpoint accepts batches, validates
   every reading against the real limits defined by the SAE J1979 standard, and
   rejects anything impossible. It then puts the batch on a durable message
   buffer so nothing is lost if the database is briefly unavailable.
3. **Stores and summarises it.** A consumer writes readings into TimescaleDB (a
   time-series extension for PostgreSQL), then derives higher-level facts in
   SQL: trips, sustained fault conditions, and trouble-code episodes.
4. **Shows it and warns about it.** A small web interface shows a fleet grid,
   per-vehicle detail and an alerts inbox. Grafana provides dashboards for the
   same data and for the health of the pipeline itself.

The engineering interest of the project is less in any one of those steps than
in making them survive failure: the buffer tolerates outages, the consumer can
run in several copies without double-writing, and the alert logic is deliberately
written so that scaling the consumer cannot change its answers.

---

## How the pipeline works

```
┌─────────────┐   HTTPS + mTLS   ┌───────────┐   ┌─────────────────┐
│ vehicle-sim │ ───────────────> │   Envoy   │ ─>│   ingest-api    │
│  (×3 → 50)  │   client cert    │  sidecar  │   │ 202/400/403/    │
│             │   per vehicle    └───────────┘   │ 413/503         │
└─────────────┘                   terminates     └────────┬────────┘
   store-and-forward                 TLS                  │ publish
   buffer, retries                                        v
                                               ┌─────────────────────┐
                                               │   NATS JetStream    │
                                               │  durable buffer +   │
                                               │  dead-letter queue  │
                                               └──────────┬──────────┘
                                                          │ pull consumer
                                                          v
┌──────────┐   ┌─────────────┐   ┌─────────────┐  ┌──────────────────┐
│ Grafana  │<──│ TimescaleDB │<──│ SQL rollups │<─│ stream-processor │
│dashboards│   │ hypertable  │   │ trips,alerts│  │  (1 → 6 copies)  │
└──────────┘   └──────┬──────┘   └─────────────┘  └──────────────────┘
                      │ read-only, owner-scoped
                      v
               ┌─────────────┐      ┌──────────┐
               │  fleet-api  │ <─── │  web-ui  │
               │  read path  │      │  browser │
               └─────────────┘      └──────────┘
```

**Reading the diagram:** data flows one way, left to right and then down. The
only way telemetry gets *in* is `ingest-api`; the only way it comes back *out*
is `fleet-api`. That asymmetry is deliberate and is why the two services have
very different security models — one authenticates a *machine* with a
certificate, the other authenticates a *person*.

### The stages in words

| Stage | Component | What happens |
|---|---|---|
| 1 | `vehicle-sim` | Models a drive cycle, samples 10 metrics at 1 Hz, batches every 2 s, POSTs them. If the POST fails it keeps the readings in a local ring buffer and retries with exponential backoff. |
| 2 | Envoy | Terminates TLS and requires a valid client certificate issued by the project's own certificate authority. Passes the verified identity to `ingest-api` in a header. |
| 3 | `ingest-api` | Checks size, then identity, then validates every reading. Publishes the batch to NATS. Returns `202` on success, or `503` with a `Retry-After` header when the buffer is unreachable. |
| 4 | NATS JetStream | Durable, disk-backed buffer. Holds 24 hours or 4 GiB, whichever comes first. Rejects new messages rather than discarding unacknowledged ones. |
| 5 | `stream-processor` | Pulls batches, writes rows, records trouble codes, opens single-sample alerts. Acknowledges a message only after its rows are committed. |
| 6 | SQL rollups | On a timer, derives trips (from gaps in the data) and sustained-condition alerts (e.g. "hot for 30 seconds") directly in SQL. |
| 7 | `fleet-api` | Read-only HTTP interface over the database. Enforces who may see which vehicle, in SQL. |
| 8 | `web-ui` / Grafana | Presentation. No business logic. |

---

## Project status

**Stage 0 is complete; Stage 2 is in progress.** The whole pipeline runs on one
laptop under Docker Compose. Kubernetes manifests exist for every component and
are debugged on `kind` (a local Kubernetes-in-Docker cluster) before being taken
to FABRIC, a real multi-node testbed. [Section 3 of the technical
plan](docs/TECHNICAL_PLAN.md) explains why that order.

### What Stage 0 demonstrated

Each row below was checked against the running stack, not merely designed:

| Claim | How it was verified |
|---|---|
| End-to-end latency under 5 seconds | `./fc.sh verify` — about 1,750 readings/minute, 0.7–2.2 s behind |
| The full API contract | `202`, `400`, `403`, `413` and `503` all returned in the right circumstances |
| One bad reading rejects the whole batch | `400` returned and **zero** rows written |
| Duplicate batches do not double-write | The same `batch_id` sent twice → `202` both times, one row stored |
| Scaling the consumer is safe | 3 replicas on one shared durable consumer → **0 duplicate rows** |
| The buffer survives an outage | NATS killed for 60 s: ingest returned `503` with `Retry-After`, simulators buffered, 2,701 readings backfilled on recovery |
| Trips are derived correctly | Gap-and-island SQL, idempotent across repeated runs |
| Alerts fire on real thresholds | Injected overheat → warning at 117 °C sustained for 30 s |
| One owner cannot see another owner's car | `owner` A requesting `sim-car-0` → **404**, not 403; `admin` → 200 |

The 404-not-403 distinction matters: a 403 would confirm the vehicle exists.

---

## Quick start (Docker Compose)

**Requirements:** Docker Desktop. That is all. `make` is optional — `./fc.sh` is
the real entry point and `Makefile` just forwards to it.

```bash
./fc.sh up        # build images and start every service
./fc.sh verify    # assert the Stage 0 exit criterion
```

The first `up` takes a few minutes because it builds five images and waits for
the database migration to finish. Subsequent starts are fast.

On first run, `fc.sh` copies `.env.example` to `.env` for you if no `.env`
exists. Nothing in `.env` needs editing to get started.

### Stopping

```bash
./fc.sh down      # stop containers, keep the data
./fc.sh nuke      # stop containers and delete the volumes (full reset)
```

Use `nuke` when the database schema has changed and you want a clean slate.

---

## What you will see

Open **<http://localhost:8088/>**. There are three views:

- **Fleet grid** — one tile per vehicle, with its latest readings and a status
  chip (healthy / warning / critical / stale).
- **Vehicle detail** — time-series charts for a single car, plus its recent
  trips.
- **Alerts inbox** — open alerts, newest first, each acknowledgeable.

**Grafana** is served behind the same origin at
**<http://localhost:8088/grafana/d/fc-fleet-overview>**. Anonymous access is
enabled, so there is nothing to log into in either interface. Grafana's
anonymous user is a *viewer* and cannot edit dashboards.

There is also a **pipeline health** dashboard covering the machinery rather than
the vehicles: ingest response codes, buffer depth, consumer lag, retry backlog.

### Reading `./fc.sh verify`

`verify` passes when readings are arriving and the pipeline is less than five
seconds behind real time:

```
+----------------------+----------+----------------+
| readings_last_minute | vehicles | seconds_behind |
+----------------------+----------+----------------+
|                 1760 |        3 |            0.7 |
+----------------------+----------+----------------+
```

It exits non-zero and names the specific check that failed, so it is usable from
scripts and continuous integration. The three checks are: readings are arriving
at all, every running simulator is represented, and the lag is under the target.

> ### ⚠ A latency trap worth knowing about
>
> If you raise `SIM_BATCH_SECONDS` or `PROCESSOR_FETCH_TIMEOUT_SECONDS`, watch
> `seconds_behind`. Each of those settings puts an independent **floor** under
> end-to-end latency, and **neither reports an error** when it pushes the system
> past the 5-second target. The pipeline simply gets slower and still looks
> healthy. [Section 14 of the plan](docs/TECHNICAL_PLAN.md) treats this as the
> most transferable lesson of Stage 0: an expiry or a delay that is never an
> error condition is the hardest kind of fault to notice.

---

## The command reference

`./fc.sh` is the single entry point for everything. Run `./fc.sh help` for the
built-in list.

### Local stack (Docker Compose)

| Command | What it does |
|---|---|
| `./fc.sh up` | Build images and start the whole stack |
| `./fc.sh down` | Stop the stack, keep volumes |
| `./fc.sh nuke` | Stop the stack and delete volumes — full reset |
| `./fc.sh verify` | Assert the Stage 0 exit criterion; exits non-zero and names the failing check |
| `./fc.sh logs [service]` | Tail logs, optionally for one service |
| `./fc.sh scale N` | Grow or shrink the simulated fleet to N vehicles (max 50) |
| `./fc.sh scale-processor N` | Run N consumer replicas — rehearses what KEDA will do automatically |
| `./fc.sh fault KIND` | Inject a fault across the fleet: `overheat`, `weak_battery`, `dtc`, `flatline`, `none` |
| `./fc.sh psql [args]` | Open a database shell, or run SQL non-interactively |
| `./fc.sh certs [N]` | Generate the local certificate authority and N vehicle certificates |
| `./fc.sh test` | Run the unit test suite |

### Kubernetes

| Command | What it does |
|---|---|
| `./fc.sh k8s-cluster` | Create the local `kind` cluster |
| `./fc.sh k8s-deps` | Install cert-manager, the certificate CSI driver and KEDA |
| `./fc.sh k8s-up` | Everything: cluster, dependencies, image build, apply |
| `./fc.sh k8s-apply` | Re-apply the manifests only |
| `./fc.sh k8s-verify` | The same exit criterion, now through mutual TLS and a NodePort |
| `./fc.sh k8s-scale N` | Scale the simulated fleet in the cluster |
| `./fc.sh k8s-logs SVC` | Tail a workload's logs |
| `./fc.sh k8s-psql` | Database shell inside the cluster |
| `./fc.sh k8s-push` | Push images to the registry for the FABRIC path |
| `./fc.sh k8s-down` | Delete the `kind` cluster |

Caveat: `scale` is capped at 50 vehicles because the seed migration creates
exactly 50 rows (`sim-car-0` through `sim-car-49`), and the database requires a
matching row before it will accept a reading. Raising the cap with an
environment variable is deliberately refused — see
[`db/README.md`](db/README.md).

---

## Demonstrations you can run

### See an alert fire

```bash
./fc.sh fault overheat     # coolant temperature begins climbing past 110 °C

# roughly two minutes later:
./fc.sh psql -c "SELECT vehicle_id, kind, severity, detail FROM alerts WHERE closed_at IS NULL;"

./fc.sh fault none         # return the fleet to healthy
```

The delay is intentional. A sustained-condition alert requires the condition to
hold for a while — a momentary spike is not a fault — and that logic lives in
the SQL rollup, which runs on a timer.

### Prove the buffer survives an outage

```bash
docker compose -f deploy/compose/docker-compose.yml stop nats
# wait a minute; ingest now returns 503 with Retry-After and the sims buffer
docker compose -f deploy/compose/docker-compose.yml start nats
./fc.sh verify             # the backlog drains and the lag returns to normal
```

### Prove scaling the consumer does not duplicate rows

```bash
./fc.sh scale-processor 3
./fc.sh psql -c "SELECT count(*) - count(DISTINCT (vehicle_id, ts, metric)) AS duplicates FROM readings;"
# expected: 0
```

---

## Configuration

All configuration arrives through environment variables, read from `.env` for
the Compose path. `.env` is not committed; `.env.example` is, and `fc.sh` copies
it for you on first run.

Each service reads variables under **one prefix matching its own name**, which
is why the prefixes below are strict.

| Variable | Default | What it controls |
|---|---|---|
| `POSTGRES_USER` | `fleet` | Database superuser name |
| `POSTGRES_PASSWORD` | `devpassword` | Database superuser password — development only |
| `POSTGRES_DB` | `fleet` | Database name |
| `FLEET_WRITER_PASSWORD` | `devwriterpassword` | Password for the least-privilege role the consumer uses |
| `GRAFANA_RO_PASSWORD` | `devgrafanapassword` | Password for Grafana's read-only database role |
| `SIM_COUNT` | `3` | How many simulated vehicles to start |
| `SIM_SAMPLE_HZ` | `1` | Samples per second per vehicle |
| `SIM_BATCH_SECONDS` | `2` | How often a vehicle sends a batch. **Raising this raises end-to-end latency.** |
| `SIM_FAULT` | `none` | Fault to inject at startup |
| `INGEST_ALLOW_INSECURE_IDENTITY` | `true` in `.env`, `false` in code | When true, trusts the vehicle ID in the request body if no certificate is present. A Stage 0 convenience that disappears in Phase 2. |
| `INGEST_MAX_READINGS_PER_BATCH` | `500` | Above this, the request gets `413` |
| `FLEET_ALLOW_DEV_IDENTITY` | `true` | When true, the read path accepts identity from plain headers. Set to `false` and every request becomes `401`. |
| `FLEET_ALLOW_DEV_WRITES` | `true` | Whether an unverified caller may acknowledge an alert |
| `GRAFANA_PORT` | `3000` | Host port for Grafana — configurable because 3000 is a popular port |
| `WEB_UI_PORT` | `8088` | Host port for the web interface |
| `FLEET_API_PORT` | `8081` | Host port for the read API |
| `LOG_LEVEL` | `INFO` | Log verbosity for every service |

Per-service settings beyond these are documented in each service's README, with
the full table of defaults.

---

## Repository layout

Every directory listed here has its own `README.md` with a full file-by-file
inventory.

| Path | What lives there |
|---|---|
| [`CLAUDE.md`](CLAUDE.md) | Mandatory operating rules for AI agents working in this repository |
| [`docs/`](docs/README.md) | The technical plan: staging, risks, schema, phase-by-phase design |
| [`libs/`](libs/README.md) | Shared Python library: the telemetry wire contract and OBD-II definitions |
| [`services/`](services/README.md) | The five runnable services |
| [`db/`](db/README.md) | Numbered SQL migrations and the script that applies them |
| [`deploy/`](deploy/README.md) | Everything about running it: Compose, Envoy, Grafana, Kubernetes, `kind`, FABRIC |
| [`tests/`](tests/README.md) | The unit test suite |
| [`tools/`](tools/README.md) | Developer utilities, currently the local certificate authority |
| [`review/`](review/README.md) | Code-review findings and decisions, kept as a written record |
| [`.github/`](.github/README.md) | Continuous integration workflow |

### The five services at a glance

| Service | Language | Role |
|---|---|---|
| [`ingest-api`](services/ingest-api/README.md) | Python / FastAPI | The only way telemetry enters. Owns the API contract and device identity. |
| [`stream-processor`](services/stream-processor/README.md) | Python | Buffer consumer → database. Stateless by design. |
| [`vehicle-sim`](services/vehicle-sim/README.md) | Python | Drive-cycle model plus a store-and-forward client. |
| [`fleet-api`](services/fleet-api/README.md) | Python / FastAPI | The read path, and the only place authorisation scope is decided. |
| [`web-ui`](services/web-ui/README.md) | Static HTML/CSS/JS on nginx | Three views, no build step. |

---

## Running on Kubernetes

```bash
cp deploy/k8s/overlays/kind/secret.env.example deploy/k8s/overlays/kind/secret.env
./fc.sh k8s-up        # create the cluster, install dependencies, build, apply
./fc.sh k8s-verify    # the same exit criterion, now through mutual TLS
```

**Requirements:** `kind`, `helm` and `kubectl` on your `PATH`, plus Docker.

This path is materially different from Compose, not just a repackaging of it:

- Vehicles authenticate with **client certificates**, one per pod, issued
  automatically at pod start.
- `ingest-api` binds **loopback only** and is reachable solely through its Envoy
  sidecar — a property of the pod's network namespace rather than a policy
  anyone has to maintain.
- **NetworkPolicies** default to deny, with specific allowances added one at a
  time.
- The consumer scales on buffer depth via **KEDA**; ingest scales on CPU via a
  HorizontalPodAutoscaler.

Full detail, and a list of the things that fail confusingly, is in
[`deploy/k8s/README.md`](deploy/k8s/README.md).

---

## Running on FABRIC

FABRIC is a national research testbed. The five-node RKE2 Kubernetes cluster is
provisioned and deployed to by one script:

```bash
python deploy/fabric/fleetctl.py check    # read-only; creates nothing
python deploy/fabric/fleetctl.py up       # slice → RKE2 → dependencies → app
```

It creates the slice, assigns addresses, installs an RKE2 server plus four
tier-labelled agents, fetches the kubeconfig, and applies the Kubernetes overlay
with the site's real addresses substituted in. Start with `check`, which is
read-only and verifies your credentials before anything is allocated.

Setup, credentials and caveats: [`deploy/fabric/README.md`](deploy/fabric/README.md).

---

## Running the tests

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

Expect roughly 720 passing and 3 skipped. The skips are deliberate: those tests
need a live database and are inert until an integration environment exists.

`requirements-dev.txt` is everything the tests need, and nothing else. There is
a second file, `requirements-report.txt`, which pins `python-docx` and
`matplotlib` for generating the written report
([`docs/report/`](docs/report/README.md)). It is kept separate on purpose: the
test and continuous-integration path should not grow a document toolchain it
never uses, so install it only if you are rebuilding the report.

**On Windows**, make sure Git's `bash` comes before WSL's on your `PATH`:

```powershell
$env:PATH = 'C:\Program Files\Git\usr\bin;' + $env:PATH
```

Two test files shell out to `bash` and will fail with confusing WSL errors
otherwise. Full explanation in [`tests/README.md`](tests/README.md).

> **Prefer `python -m pytest` over `./fc.sh test`.** `fc.sh` sources `.env` with
> `set -a` before dispatching any subcommand, which exports
> `INGEST_ALLOW_INSECURE_IDENTITY=true` into the test process and fails three
> tests that assert the *default* is false. Continuous integration runs `pytest`
> directly for this reason.

---

## Design decisions worth understanding

These are the choices most likely to surprise you, each with the reasoning.

### The vehicle ID comes from the certificate, never the request body

`services/ingest-api/app/identity.py` is the only place allowed to decide who a
device is. A batch that claims to be from `sim-car-7` while presenting
`sim-car-3`'s certificate is rejected with `403`. In Stage 0 there are no
certificates yet, so `INGEST_ALLOW_INSECURE_IDENTITY=true` falls back to the
body — and that flag disappears in Phase 2.

### The consumer is stateless on purpose

KEDA will run up to six replicas off one shared durable consumer, so there is no
per-vehicle ordering and no replica affinity. Any in-memory window — "this car
has been hot for 30 seconds" — would be **wrong the moment it scaled past one
replica**, and would pass every single-replica test. Trips and
sustained-condition alerts are therefore SQL on a timer. See
[plan §6.3](docs/TECHNICAL_PLAN.md).

### Authorisation lives in SQL, not in the handler

Scope is a predicate inside each query in `services/fleet-api/app/queries.py`,
so an `owner` receives a **404** — never a 403 — for a vehicle that is not
theirs. Putting the check in the query rather than around it means a new endpoint
cannot forget to apply it.

### The web UI's "viewing as" switcher is a deliberately obvious stub

Keycloak is Phase 3. Until it exists, `fleet-api` takes the caller from
`X-Fleet-User` and `X-Fleet-Role` headers, which anyone can set. This is the
same documented gap as Grafana's anonymous access and acceptable for the same
reason: the cluster is reachable only through an SSH bastion tunnel. What is
*not* stubbed is the rule underneath. Switching the dropdown to "owner A" and
watching half the fleet disappear is that rule being demonstrated, not simulated.

### The vehicle ID equals the pod name

In Kubernetes the simulator is a StatefulSet named `sim-car`, so its pods are
`sim-car-0`, `sim-car-1`, and so on. That makes four identifiers one:

```
pod name == hostname == certificate CN == vehicle_id
```

Nothing translates between them, so nothing can disagree. This is why the seed
migration uses unpadded, zero-based IDs.

### Retention is not optional

At 50 cars this writes roughly 43 million rows per day, about 3–4 GB. The
cluster's storage claim is 20 GiB. Compression and retention policies are
therefore part of the schema, not an afterthought — see
[`db/README.md`](db/README.md).

---

## Known limitations

These are expected and scheduled, not oversights.

### In the Compose path specifically

- **No transport security.** Plain HTTP, and `ingest-api` binds `0.0.0.0`
  instead of loopback. Anything on the Docker network can forge the header that
  carries client-certificate identity. Fixed in Phase 2 by Envoy and mutual TLS,
  after which ingest is reachable only through its sidecar.
- **Vehicle identity is claimed from a shared volume** rather than proven with a
  certificate. This emulates the StatefulSet ordinals the Kubernetes path needs.

### Across both paths

- **No user authentication.** Grafana is anonymous and the read API trusts
  headers. Keycloak, JSON Web Tokens and row-level security arrive in Phase 3.
- **Envoy does not reload its certificate.** It reads the file once at startup,
  so the server certificate's renewal needs a pod restart that nothing currently
  performs. Tracked, with the fix identified — see
  [`deploy/k8s/README.md`](deploy/k8s/README.md).
- **The root certificate authority key lives in the application namespace.**
  Possession of it mints a certificate for any vehicle. Tracked as finding
  B-214; the durable fix is a separate namespace.

---

## Troubleshooting

| Symptom | Cause and fix |
|---|---|
| `./fc.sh test` fails three identity tests | `fc.sh` exports `.env` into the test process. Run `python -m pytest tests/ -q` instead. |
| Tests fail with `\x00` between every character, or `Bash/Service/E_UNEXPECTED` | WSL's `bash` is being used. Put Git's `usr/bin` first on `PATH`. |
| `ModuleNotFoundError: No module named 'fc_common'` | Dependencies are not installed: `python -m pip install -r requirements-dev.txt` |
| `verify` says `readings_last_minute = 0` | The stack is up but data is not flowing. Check `./fc.sh logs vehicle-sim` and `./fc.sh logs ingest`. |
| `verify` says `seconds_behind` is large | Either the consumer is behind, or `SIM_BATCH_SECONDS` / `PROCESSOR_FETCH_TIMEOUT_SECONDS` was raised. Check `./fc.sh logs processor`. |
| `verify` says `vehicles = 2, expected 3` | A simulator crashed or failed to claim an identity. Check `./fc.sh logs vehicle-sim`. |
| Ingest returns `413` unexpectedly | The batch exceeded 500 readings or 1 MiB. Lower `SIM_MAX_READINGS_PER_BATCH`. |
| Ingest returns `503` with `Retry-After` | NATS is unreachable. This is correct behaviour, not a bug — the simulators will buffer and backfill. |
| Grafana's port is already in use | Set `GRAFANA_PORT` in `.env` to something free. |
| Scaling past 50 vehicles is refused | The seed migration creates exactly 50 rows. This refusal is deliberate; see [`db/README.md`](db/README.md). |
| A pod is `Running` but no data arrives after about 90 days | Envoy's certificate expired and it never reloaded. Restart the ingest deployment. |

---

## Where to read next

- [`CLAUDE.md`](CLAUDE.md) — mandatory rules if you are an AI agent
- [`docs/TECHNICAL_PLAN.md`](docs/TECHNICAL_PLAN.md) — the full design record
- [`services/README.md`](services/README.md) — how the five services fit together
- [`deploy/README.md`](deploy/README.md) — every way of running this
- [`tests/README.md`](tests/README.md) — what is tested and how to run it
- [`review/README.md`](review/README.md) — the written record of code review
