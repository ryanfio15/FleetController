# `services/fleet-api/app/` — source modules

Four modules: the application and its routes, identity resolution, every SQL
statement, and configuration.

Parent: [`services/fleet-api/README.md`](../README.md)

| File | Lines | Responsibility |
|---|---|---|
| `main.py` | 551 | The routes, the connection pool lifecycle, presentation logic, metrics |
| `queries.py` | 359 | **Every** statement the service runs, with the scope predicate baked in |
| `identity.py` | 108 | Resolving who is asking and how much they may see |
| `settings.py` | 111 | Configuration, read from `FLEET_`-prefixed environment variables |

---

## `identity.py` — who is asking

### The `Caller` object

Everything downstream consumes a `Caller`, **never a header**:

| Field | Meaning |
|---|---|
| `user_id` | The user identifier — eventually Keycloak's `sub` |
| `role` | One of the three known roles |
| `verified` | `False` while the development header path is in use |

### The roles

```python
ROLES        = frozenset({"owner", "admin", "operator"})
SCOPED_ROLES = frozenset({"owner"})
```

These map onto what Keycloak's `realm_access.roles` will provide. Anything else
is **rejected rather than defaulted** — a typo'd role silently becoming `owner`
would deny a real operator, and silently becoming `admin` would be the opposite
and worse.

Only `owner` is scoped. `operator` provisions devices and `admin` administers;
both need the whole fleet to do their job.

### Input handling

| Input | Treatment |
|---|---|
| Role casing and whitespace | Normalised — `" Admin "` resolves to `admin` |
| An empty header | Treated as **absent**, not invalid |
| A malformed user identifier | Rejected at the edge; validated as a 36-character UUID |
| No headers at all | Falls back to the configured defaults — `owner`, never `admin` |
| `allow_dev_identity` disabled | Returns `None`, which the routes turn into `401` |

`from_headers(...) -> Caller | None`, where `None` means `401`. Phase 3 replaces
exactly this function with token validation; nothing else changes.

---

## `queries.py` — every statement in one file

Keeping them in one file is what makes the authorisation rule *reviewable*. You
can read every statement that touches a vehicle in one sitting and confirm each
carries the predicate.

### The statements

| Constant | Used by |
|---|---|
| `FLEET` | The fleet grid |
| `SERIES` | Time-series charts |
| `TRIPS` | A vehicle's journeys |
| `ALERTS` | The alerts inbox |
| `ACK` | Acknowledging an alert — the only write |
| `ACK_LOOKUP` | Confirming the alert is in scope before acknowledging it |
| `SUMMARY` | Fleet-wide counts |
| `READYZ` | `SELECT 1` |

A test asserts this list is **exhaustive** — a statement added elsewhere in the
service fails the suite.

### Convention 1 — the scope predicate is in the `WHERE` clause

```sql
(%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
```

Every vehicle-touching statement carries it, and a test checks each one
individually. The database enforces scope on every path, including paths added
later.

This is the hand-rolled stand-in for row-level security. The real version sets a
session variable inside the transaction and puts policies on the tables; moving
to it means **deleting** this predicate, not restructuring anything. Until then
the service connects as a role with table access, so this predicate is the only
thing enforcing scope — which is exactly why it lives in SQL, where it can be
read.

### Convention 2 — every read of `readings` is bounded

Bounded by **time** or by **vehicle**. `readings` is a hypertable with a year of
chunks ahead of it, and an unbounded scan is the one query here capable of
hurting a shared database.

A time bound must also be **no wider than the output can use**. Fetching a day
of rows to draw 200 pixels is waste, not safety.

Three tests cover this: every scan is bounded, no statement scans wider than its
horizon, and `FLEET` reads `readings` exactly twice — for two different reasons,
which is deliberate rather than an accident of refactoring.

### The `last_seen` lateral — looks wrong, is not

`FLEET`'s `last_seen` is a correlated `max(ts)` with **no time predicate**. It is
bounded by the scoped vehicle set instead, and the `(vehicle_id, ts DESC)` index
makes it affordable.

Affordable is not free, and not constant-time per vehicle. Because `readings` is
a hypertable, that index exists *per chunk*, and `max(ts)` plans as
`Limit -> ChunkAppend`, walking chunks newest-first until it finds one holding a
row for that vehicle. The real cost is **vehicles × chunks back to that
vehicle's last reading**. Measured on migration 004's 85-chunk shape: 2 shared
buffer hits for a car reporting now, 86 for one dark a week.

That is the uncomfortable part — it is most expensive for exactly the vehicles
you are looking at when something is wrong. The source comment carries the
whole-statement numbers that still make it the right trade, and names the
coupling to the retention settings in migration 004. A separate test asserts
`last_seen` is **exact** and not derived from the windowed common table
expression, because deriving it would make a stale vehicle appear to have no
data at all.

### Interval construction

`series_window(...)` and `MIN_WINDOW_HOURS` build intervals from **numbers**, not
formatted strings. Tests assert that no statement builds an interval out of
text, that a tiny value does not produce exponent notation (`1e-08` must not
become a literal `1e-08`), that the window is clamped to `max_window_hours`, and
that the bucket width is **ceiled** so a caller can never obtain more points
than the cap.

---

## `main.py` — routes and presentation

The routes do presentation and nothing else: deriving a status chip, choosing a
bucket width, turning an empty result into `404`. All authorisation is in the
SQL; all identity is in `identity.py`.

### What is deliberately absent

Device provisioning — `POST /api/v1/devices` and the certificate revocation
endpoint — is **not** here. Those sign certificates, which needs the
cert-manager seam, and they belong with the Keycloak work rather than ahead of
it.

### Reliability details

| Behaviour | Why |
|---|---|
| The pool does not make startup depend on the database | The service serves and returns a correct `503` instead of failing to start |
| A pool or statement timeout is a counted **`503`**, not a `500` | It is a capacity signal, not a bug; alerting should treat them differently |
| Every response is counted, **including ones no route returns** | A `404` from the framework itself is still a response worth seeing |
| An unhandled exception has a handler that logs | Otherwise a `500` leaves nothing behind to diagnose |
| The request metric label **cannot be driven by the caller** | Otherwise an attacker could inflate metric cardinality without limit |
| The access log is **not disabled** | A test asserts this; logs are the only record of who asked for what |
| Operational endpoints sit outside `/api` | So exposing the API does not expose them |
| Every `/api` route depends on `Caller` | A test asserts it, so a new endpoint cannot skip identity |
| Response helpers are called with their declared arity | A test catches the mismatch that would otherwise only appear on an error path |

### Presentation rules with security relevance

The Grafana embed URL and the Grafana navigation link are **withheld from the
`owner` role**, and the browser-side role gate matches the server's scoped
roles. A test asserts the two agree — a browser gate that is more permissive
than the server's would be a disclosure, and one that is less permissive would
be a confusing dead link.

---

## `settings.py` — configuration

`pydantic-settings` with `env_prefix="FLEET_"` and `extra="ignore"`.

`db_dsn` is **required with no default**, and a test asserts that **no settings
default contains a credential**.

The full table is in the [service README](../README.md#configuration). The
defaults that matter most:

| Setting | Default | Why |
|---|---|---|
| `allow_dev_identity` | `False` | Fails closed; every request becomes `401` |
| `allow_dev_writes` | `False` | An unverified caller cannot mutate |
| `dev_role` | `owner` | **Not `admin`.** It used to be, which authorised a header-less request over the whole fleet — finding A-203. |
| `host` | `0.0.0.0` | Public, unlike ingest — this service sits behind an ingress controller |

---

## Changing this service

1. Read the comments in `queries.py` first. The `last_seen` lateral in
   particular carries measured numbers you should not discard.
2. **Any new endpoint touching a vehicle must use a statement from
   `queries.py`** that carries the scope predicate. Do not add the check in
   Python.
3. Run the tests:
   ```bash
   python -m pytest tests/unit/test_fleet_scope.py \
                    tests/unit/test_fleet_api_hardening.py -v
   ```
4. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1.

---

## Related reading

- [`services/fleet-api/README.md`](../README.md) — endpoints, configuration, gotchas
- [`db/migrations/README.md`](../../../db/migrations/README.md) — the tables, and the `fleet_api` role's grants
- [`services/web-ui/README.md`](../../web-ui/README.md) — the consumer, and the role switcher
