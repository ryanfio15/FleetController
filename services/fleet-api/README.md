# `services/fleet-api/` — the read path

Everything the web interface knows comes from this service. It is the mirror
image of the ingest API: that one is the only way telemetry gets *in*, this one
is the only way it comes back *out*.

It is also the **only place authorisation scope is decided** — and that decision
lives in SQL rather than in request handlers, for reasons explained below.

Parent: [`services/README.md`](../README.md) · Source:
[`app/`](app/README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §6.6

---

## Contents

| File | What it is |
|---|---|
| `Dockerfile` | Builds the image. Non-root user `app`, user ID 10001. Build context is the repository root. |
| `requirements.txt` | Pinned dependencies: FastAPI, uvicorn, `psycopg` with its pool, the Prometheus client. |
| [`app/`](app/README.md) | Python source — four modules. |

---

## Why it differs from the ingest API

The two services are deliberately asymmetric, because they authenticate
different kinds of thing:

| | `ingest-api` | `fleet-api` |
|---|---|---|
| Authenticates | A **machine**, with a client certificate | A **person**, with a token (eventually) |
| Network exposure | Binds `127.0.0.1`, reachable only through an Envoy sidecar | Binds `0.0.0.0`, sits behind an ingress controller |
| Health probes | `exec`, because loopback is unreachable from the kubelet | Plain HTTP `GET` |
| Direction | Write only | Read, plus one write |

---

## The endpoints

| Method and path | What it returns |
|---|---|
| `GET /api/v1/summary` | Fleet-wide counts: vehicles, open alerts, status breakdown |
| `GET /api/v1/vehicles` | The fleet grid: one entry per vehicle with its latest readings and a status |
| `GET /api/v1/vehicles/{vehicle_id}` | Detail for one vehicle |
| `GET /api/v1/vehicles/{vehicle_id}/series` | Time series for charting, bucketed to fit the requested window |
| `GET /api/v1/vehicles/{vehicle_id}/trips` | Derived journeys for that vehicle |
| `GET /api/v1/alerts` | The alerts inbox |
| `POST /api/v1/alerts/{alert_id}/ack` | **The only write.** Acknowledges an alert. |
| `GET /healthz` | Liveness — never touches the database |
| `GET /readyz` | Readiness — runs `SELECT 1` |
| `GET /metrics` | Prometheus metrics |

The operational endpoints sit deliberately **outside** the `/api` prefix, so an
ingress rule or a policy that exposes the API does not accidentally expose them,
and vice versa. A test asserts this.

Every `/api` route depends on a resolved caller. A test asserts that too — so a
new endpoint cannot be added without identity resolution.

---

## Authorisation: the rule and where it lives

### The rule

| Role | What they see |
|---|---|
| `owner` | **Only their own vehicles.** A vehicle they do not own is `404`. |
| `operator` | The whole fleet — they provision devices |
| `admin` | The whole fleet — they administer it |

Only `owner` is scoped. An unknown role is **rejected, not defaulted**: a typo
silently becoming `owner` would deny a real operator, and silently becoming
`admin` would be the opposite and much worse.

### Why `404` and not `403`

A `403` confirms the resource exists, which is itself a disclosure. An owner
asking about someone else's car is told the car does not exist.

### Why the rule lives in SQL

Every statement touching a vehicle carries the same predicate in its `WHERE`
clause:

```sql
(%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
```

The scope is therefore enforced by the database on **every** path, including
paths added later. An endpoint that forgets it fails to work against these
query constants rather than quietly over-sharing. Putting the check *around* the
query instead of *inside* it is the version of this that goes wrong.

This is a hand-rolled stand-in for PostgreSQL row-level security, which is the
Phase 3 target. Moving to the real thing means deleting the predicate and
setting a session variable inside the transaction — not restructuring the
service.

---

## Identity, and the deliberate stub

Keycloak is Phase 3. Until it exists, the caller is resolved from gateway
headers:

| Header | Meaning |
|---|---|
| `X-Fleet-User` | The user identifier, validated as a UUID |
| `X-Fleet-Role` | One of `owner`, `operator`, `admin` — case-insensitive and trimmed |

**Anyone can set these headers.** That is a known, documented gap, acceptable
for the same reason as Grafana's anonymous access: the cluster is reachable only
through an SSH bastion tunnel.

What is **not** stubbed is the rule underneath. The web interface's "viewing as"
switcher changes these headers; switching it to "owner A" and watching half the
fleet disappear is the authorisation rule being *demonstrated*, not simulated.

The module keeps the shape Phase 3 needs. Swapping in token validation means
replacing one function — `from_headers` — and nothing else, because everything
downstream consumes a `Caller` object and never a header.

### The fail-closed defaults

| Setting | Default | Effect |
|---|---|---|
| `FLEET_ALLOW_DEV_IDENTITY` | `False` | With this off, **every request is `401`** |
| `FLEET_ALLOW_DEV_WRITES` | `False` | An unverified caller may not acknowledge an alert |

The Compose path sets both `true` deliberately; Kubernetes does not. A
credential-less caller resolves to `owner` — not `admin`. That ordering was a
real finding (A-203): the default used to be `admin`, which meant a header-less
request was authorised over the whole fleet.

The one write is additionally gated on the caller being verified, so the
read-only demonstration path cannot mutate data unless the demo flag is
explicitly on.

---

## Query safety

Two conventions hold across every statement, and both are enforced by tests.

### 1. The scope predicate is in SQL, never in Python

Covered above.

### 2. Every read of `readings` is bounded — by time or by vehicle

`readings` is a hypertable with a year of chunks ahead of it. A scan bounded by
neither is the one query here capable of hurting a shared database. A time bound
is also required to be **no wider than the output can use** — fetching a day of
data to draw 200 pixels is waste, not safety.

One case is worth knowing because it looks like a violation and is not: the
fleet grid's `last_seen` is a correlated `max(ts)` with **no time predicate at
all**. It is bounded by the *scoped vehicle set* instead, and an index on
`(vehicle_id, ts DESC)` makes that affordable — but not free. Because `readings`
is a hypertable, that index exists per chunk and the plan walks chunks
newest-first until it finds a row for the vehicle. Its cost is therefore
*vehicles × chunks back to that vehicle's last reading*: cheap for a car
reporting now, much more expensive for one that has been dark a week — which is
precisely the vehicle you are looking at when something is wrong. The source
comment carries the measured numbers and the coupling to the retention settings.

### Other protections

- **A statement timeout is set server-side** on every statement, so a
  pathological plan cannot run indefinitely.
- **A database timeout is a counted `503`, not a `500`.** It is a capacity
  problem, not a bug, and the distinction matters for alerting.
- **Series intervals are built from numbers, not formatted strings.** No
  statement constructs an interval out of text — that is how an injection point
  appears in time-series code.
- **Tiny window values do not produce exponent-notation intervals.** A window of
  `1e-08` hours must not become the literal string `1e-08`.
- **The bucket width is ceiled, not rounded**, so a request can never ask for
  more points than the cap.
- **The series window is clamped** to `max_window_hours`.
- **The pool does not make startup depend on the database.** The service serves
  before the database is reachable, returning a correct `503`.
- **The request metric label cannot be driven by the caller**, which would
  otherwise allow unbounded metric cardinality.

---

## Configuration

All variables take the `FLEET_` prefix.

| Variable | Default | What it controls |
|---|---|---|
| `FLEET_DB_DSN` | **required** | Database connection string. No default on purpose. |
| `FLEET_DB_POOL_MIN` | `1` | Minimum pooled connections |
| `FLEET_DB_POOL_MAX` | `10` | Maximum — sized for the web interface's fan-out |
| `FLEET_DB_POOL_TIMEOUT_S` | `5.0` | How long to wait for a connection before `503` |
| `FLEET_STATEMENT_TIMEOUT_MS` | `5000` | Server-side statement timeout |
| `FLEET_HOST` | `0.0.0.0` | Listen address — public, unlike ingest |
| `FLEET_PORT` | `8081` | Listen port |
| `FLEET_ALLOW_DEV_IDENTITY` | `False` | Accept identity from headers. **`False` makes every request `401`.** |
| `FLEET_ALLOW_DEV_WRITES` | `False` | Let an unverified caller acknowledge an alert |
| `FLEET_DEV_USER_ID` | `1111...1111` | The user identifier assumed on the dev path |
| `FLEET_DEV_ROLE` | `owner` | The role assumed when none is supplied. **Not `admin`** — that was finding A-203. |
| `FLEET_STALE_AFTER_SECONDS` | `45` | How long before a vehicle is shown as stale |
| `FLEET_MAX_SERIES_POINTS` | `2000` | Cap on returned chart points |
| `FLEET_MAX_WINDOW_HOURS` | `6` | Cap on a series window |
| `FLEET_MAX_ROWS` | `500` | Cap on list endpoints |

The readiness probe's timeout is deliberately longer than the statement timeout.
Otherwise a slow query would fail the probe and the pod would be restarted for
being busy.

---

## Running it

```bash
# As part of the stack
./fc.sh up
./fc.sh logs fleet-api

# Query it
curl -sS http://localhost:8081/api/v1/summary \
  -H 'X-Fleet-User: 11111111-1111-1111-1111-111111111111' \
  -H 'X-Fleet-Role: admin'

# See the authorisation rule work
curl -sS http://localhost:8081/api/v1/vehicles/sim-car-0 \
  -H 'X-Fleet-User: 22222222-2222-2222-2222-222222222222' \
  -H 'X-Fleet-Role: owner'
# -> 404 if sim-car-0 belongs to the other owner
```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Every request returns `401` | `FLEET_ALLOW_DEV_IDENTITY=false` and no identity provider exists yet | Set it `true` for local use |
| `404` for a vehicle you can see in the database | Owner scoping, working correctly. `404` rather than `403` is deliberate | Use the `admin` role |
| `403` on acknowledging an alert | `FLEET_ALLOW_DEV_WRITES=false` and the caller is unverified | Set it `true` locally |
| An unknown role is rejected rather than defaulted | Intentional — a typo must not resolve to a role | Use `owner`, `operator` or `admin` |
| `503` under load | Pool timeout or statement timeout. A capacity signal, not a bug | Raise the pool, or find the slow query |
| The fleet grid is slow when vehicles have gone dark | The `last_seen` lateral walks chunks back to each vehicle's last reading | Expected; see the source comment for the measured trade |
| The readiness probe flaps under load | Its timeout must exceed the statement timeout | Already the case; check if either was changed |
| Charts look coarser than requested | The bucket width is ceiled and points are capped at 2,000 | Raise `FLEET_MAX_SERIES_POINTS` |

---

## Related reading

- [`app/README.md`](app/README.md) — module-by-module detail, including every query
- [`services/web-ui/README.md`](../web-ui/README.md) — the only consumer
- [`db/migrations/README.md`](../../db/migrations/README.md) — the tables and the `fleet_api` role
- [`tests/README.md`](../../tests/README.md) — `test_fleet_scope.py`, `test_fleet_api_hardening.py`
