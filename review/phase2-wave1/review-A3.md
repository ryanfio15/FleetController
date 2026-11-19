# review-A3 — Phase 2 re-review of F3 (fleet-api, web-ui, authorization surface)

Reviewer **A3**. Target: `review/phase2-wave1/F3.md` and the diff it claims to describe.
Reviewed the diff, not the report. Baseline §3 reproduced before and after.

## Verdict table

| Finding | Verdict |
|---|---|
| **A-201** CRITICAL — unscoped Grafana embed | **CHANGES REQUESTED** (client half correct; test hole + server half unassigned) |
| A-202 — dev-identity default | **APPROVE** |
| A-203 — verified write gate + `FLEET_ALLOW_DEV_WRITES` | **APPROVE** |
| A-204 — timeout / pool / 503 / window | **APPROVE** |
| A-205 — `FLEET` window | **CHANGES REQUESTED** (narrowing is *not* output-identical; undeclared) |
| A-206 — `open(wait=False)` | **APPROVE** |
| A-207 — 5xx observability | **APPROVE** (and the open `scope["route"]` question is now settled) |
| A-208 — `make_interval` + floor | **APPROVE** |
| A-209 — CSP on both configs | **APPROVE** |
| A-210 — `db_dsn` required | **APPROVE** |
| `_ok`/`_not_found` arity (inherited breakage) | **APPROVE** |
| `QUERY_SECONDS` label rename `route`→`statement` | **SAFE** |

Test suite: `python -m pytest tests/ -q` → **300 passed, 5 skipped in 2.82s**. Matches F3's claim.
Baseline was 62 passed; the delta is additive, no pre-existing test was deleted —
`test_readings_queries_are_time_bounded` was reshaped in place, which is the only
rewrite, and it is analysed under A-205 below.

---

## How this review was verified

Three things were available that F3 did not use, and they turn most of this review
from reasoning into measurement. All are throwaway `docker run --rm` on
already-present images (guardrail 4 permits this; no compose/`fc.sh` command was run,
no cert script, read-only git).

1. **The built `fleetcontroller-fleet-api:latest` image contains starlette 0.41.3 and
   fastapi 0.115.6.** F3's "no starlette exists anywhere on the filesystem" was true of
   the *host*; the image has it, which settles A-207 empirically.
2. **The current working-tree source can be driven inside that image** by piping
   `tar c -C services/fleet-api app` into the container and running a raw-ASGI harness
   (no httpx in the image, so `TestClient` was unavailable — a hand-rolled scope/receive/
   send was used instead). This executes the *real* app including the middleware stack,
   the exception handlers and the dependency.
3. **`timescale/timescaledb:2.17.2-pg16` is present**, so migrations 001–003 were applied
   to a throwaway instance and the real statements were run with psycopg-bound
   parameters. The container was started `--rm`, stopped and removed; a throwaway
   network and two stub upstreams for the nginx test were likewise created and removed.
   No existing container, volume, image or network was touched.

---

## A-201 — CRITICAL — the unscoped Grafana embed → **CHANGES REQUESTED**

### What was checked, and what is right

The client-side half is correctly done and is a slightly larger fix than the finding
literally asked for, in the right direction.

* **The iframe.** Exactly one `<iframe` remains in `app.js` (`grep -c` = 1), inside
  `grafanaSection()` (`app.js:268-288`), behind `if (state.role === 'owner') return …`
  — an early return, so for an `owner` the iframe markup is never *generated*, not
  merely hidden. `view-source` shows nothing. The call site is `app.js:378`, inside
  `viewVehicle`'s `draw()`, so the role is re-evaluated on every redraw rather than
  captured once.
* **The nav link.** `index.html:34-35` gains `data-grafana`; `syncGrafanaNav()`
  (`app.js:293-296`) toggles `.hidden` on it, and `.hidden { display: none !important; }`
  exists at `styles.css:42`. This is beyond A-201's literal "lines 325-332" wording and
  the extension is correct: the link opened the same unscoped dashboard in a new tab, so
  leaving it would have reintroduced the disclosure verbatim.
* **Is the toggle actually reached?** Yes. `syncGrafanaNav()` is called from `route()`
  (`app.js:494`), and the role selector's `change` handler (`app.js:505-512`) sets
  `state.role` and then calls `route()`. So switching admin→owner re-hides the link in
  the same tick as the view redraw. `hashchange` → `route()` covers deep links and the
  initial `route()` at `app.js:515` covers first paint.
* **Role strings the switch does not cover.** None today. `identity.py:31` is
  `SCOPED_ROLES = frozenset({"owner"})` and `ROLES = {"owner","admin","operator"}`; the
  selector (`index.html:47-52`) can only emit `admin`, `operator`, `owner:<uuid-A>`,
  `owner:<uuid-B>`, and `state.role` is `value.split(':')[0]`. So
  `state.role === 'owner'` is exactly the complement of `Caller.sees_whole_fleet` as the
  code stands.
* **Stale template / second render path.** There is no other Grafana markup anywhere in
  `services/web-ui/` — one `src="/grafana/` (the iframe) and one `href="/grafana/`
  (the nav link). `viewFleet` and `viewAlerts` contain neither.
* **Admin/operator unchanged.** Verified by reading `grafanaSection`: the non-owner
  branch is byte-identical to the markup that was deleted from `viewVehicle`, including
  the `encodeURIComponent(vehicleId)` on `var-vehicle` and the §6.7 comment. F3's own
  `node` run (`admin iframe:true`, `operator iframe:true`, `owner iframe:false`) agrees.

### Required change 1 — the nav-link half is untested where it matters

`test_the_grafana_nav_link_is_withheld_from_owner` reads only the *body* of
`syncGrafanaNav`. Nothing asserts that the function is **called**, and nothing asserts
that the `.hidden` class still means `display:none`. Deleting `syncGrafanaNav();` from
`route()`, or deleting `styles.css:42`, re-opens the owner's route to the unscoped
dashboard **with all 300 tests green**. That fails the "the tests genuinely exercise the
defect" bar for the half of A-201 that F3 added past the finding's wording.

> **Required:** in `tests/unit/test_fleet_api_hardening.py`, add to
> `test_the_grafana_nav_link_is_withheld_from_owner`:
> (a) `assert "syncGrafanaNav()" in _js_function(src, "route")` — the call site;
> (b) `assert re.search(r"\.hidden\s*\{[^}]*display:\s*none", STYLES_CSS.read_text(...))`
> — the class the toggle depends on.
> Both are one-liners and both are mutation-checkable the same way F3 checked the rest.

### Required change 2 — the role test is duplicated prose, not shared truth

`state.role === 'owner'` is a second, hand-maintained copy of `SCOPED_ROLES`. Adding a
scoped role in P3 (say a read-only `viewer`) updates `identity.py` and silently does
*not* update the browser, which re-opens exactly this disclosure for the new role. The
API already returns `role` from `/api/v1/summary` but **not** `whole_fleet`.

> **Required (cheapest form):** add a test that pins the duplication —
> assert the set of role literals compared against `state.role` in `app.js` equals
> `identity.SCOPED_ROLES`, so adding a scoped role fails the suite until the UI is
> updated. (The better fix — have `/summary` return `whole_fleet` and gate the UI on it
> — is an API-contract change under guardrail 6 and should be a Wave-2 decision, not
> smuggled in here.)

### Not F3's to fix, but A-201 does not close without it — **lead decision**

A-201's fix had four parts. F3 landed part (1) only, which is all its slice contains.
Verified still outstanding, on this branch, in the working tree:

```
$ git status --porcelain deploy/grafana deploy/k8s/base/grafana.yaml
(empty — unmodified)
$ grep -c owner_id deploy/grafana/dashboards/fleet-overview.json
0                     # across 8 rawSql panels
$ grep -nE 'ANONYMOUS|ALLOW_EMBEDDING' deploy/compose/docker-compose.yml
234:      GF_AUTH_ANONYMOUS_ENABLED: "true"
235:      GF_AUTH_ANONYMOUS_ORG_ROLE: Admin
237:      GF_SECURITY_ALLOW_EMBEDDING: "true"
```

So: the dashboard is still unscoped, the `vehicle` template variable still enumerates
every vehicle ID, the datasource is still the owning role, and anonymous Grafana is
still `Admin` — i.e. arbitrary SQL including DML as the table owner for anyone who
reaches the ingress. An owner who types `/grafana/d/fc-fleet-overview` still sees
everything. F3's code comment (`app.js:264-266`) says this plainly and honestly —
"it is *not* a security boundary on its own" — which is the correct framing, but it
means **the CRITICAL is mitigated, not resolved.** `deploy/grafana/**` and
`deploy/k8s/base/grafana.yaml` are B3's files per the §6 ownership map.

> **Lead decision required:** A-201 must stay open and be assigned (B3 / Wave 2) for
> parts (2)–(4). My recommendation, unchanged from Phase 1, is that part (4) —
> anonymous `Viewer` instead of anonymous `Admin` — is a one-line change that removes
> the arbitrary-DML vector at no cost to the Stage 0 exit criterion, and should go in
> the same wave as a read-only datasource role.

---

## A-202 — dev-identity default → **APPROVE**

`settings.py:60-65` is `allow_dev_identity: bool = False`, and the comment keeps the
reasoning. Both deployment paths still opt in explicitly
(`docker-compose.yml:182`, `fleet-api.yaml`), so nothing in the stack changes.

Verified in the real app, with the defaults and no `X-Fleet-*` headers — this is
A-202's `Verify:` line, executed:

```
allow_dev_identity = False | allow_dev_writes = False | dev_role = owner
A  GET /api/v1/vehicles  no headers, dev identity OFF
    -> 401 route='/api/v1/vehicles' body='{"detail":"no usable identity (X-Fleet-User / X-Fleet-Role)"}'
```

Previously 200. Tests: `test_dev_identity_defaults_to_disabled` plus
`test_the_explicit_opt_in_still_works`, which is the right pair — the second one is
what stops a future reviewer "simplifying" the default back by deleting the env vars.

---

## A-203 — the verified write gate and `FLEET_ALLOW_DEV_WRITES` → **APPROVE**

### The flag's blast radius, item by item

| Requirement | Verdict | Evidence |
|---|---|---|
| default `False` | ✓ | `settings.py:85` `allow_dev_writes: bool = False`; probe printed `allow_dev_writes = False` with a clean env |
| exactly one reader | ✓ | `main.py:501` is the only `settings.allow_dev_writes` in the service (`test_the_flag_unlocks_no_other_write_path` asserts `readers == {"ack_alert"}`) |
| scoped to the ack route only | ✓ | the same test asserts `ack` is still the only non-GET `/api` route; confirmed independently by reading the five `@app.get` + one `@app.post` decorators |
| no role can substitute | ✓ | `Caller.may_write` never reads `self.role`; **measured live** — `admin` and `owner` both got 404 with the flag off |
| gate precedes the write | ✓ | **measured, not grepped** — the refusal returned instantly, while every path that reaches `_fetch` took the full 5 s pool timeout against a dead DB. The guard provably short-circuits before any SQL |

Live, against a real TimescaleDB with two owners seeded from migration 002
(owner A = odd cars, owner B = even):

```
== ack: the write, flag OFF ==
  owner A acking owner B's alert 1      404  '{"detail":"no alert 1"}'
  admin acking alert 1                  404  '{"detail":"no alert 1"}'
  owner A acking own alert 2            404  '{"detail":"no alert 2"}'
== ack: the write, flag ON ==
  owner A acking owner B's alert 1      404  '{"detail":"no alert 1"}'    <- predicate still applies
  owner A acking own alert 2            200  '{"alert_id":2,"vehicle_id":"sim-car-1",...}'
  re-ack (idempotency)                  200  same acked_at
```

The fourth line is the one that matters for the flag's blast radius: **the flag relaxes
the `verified` check and nothing else.** Owner A with the flag on still cannot touch
owner B's alert, because `queries.ACK` carries the scope predicate inside the `UPDATE`.
The concession is exactly "an unverified dev-header caller may ack alerts it can
already see", which is what the settings comment claims. Every refusal is the ordinary
404 with the same body as a missing alert, so the write path is not an alert-ID oracle,
and each one logs `"unverified caller attempted a write"` with the role.

### `Caller.may_write` in `identity.py` rather than inline — the fixer's argument holds

I checked the premise rather than taking it: `identity.py` imports `dataclasses` and
nothing else, so `test_the_flag_does_not_depend_on_the_role`,
`test_an_unverified_caller_may_not_write_when_the_flag_is_off`,
`test_the_demo_flag_lets_the_dev_header_caller_ack` and
`test_a_verified_caller_never_needs_the_flag` are real executable assertions over the
whole 2×3 truth table in a CI that installs no fastapi. Inline in `ack_alert` they would
have been reachable only by `ast`. The decision is right, and the docstring's
"Keep it that way" is the correct instruction to leave behind. It also puts the
authorization decision next to `sees_whole_fleet`, which is where a reviewer looks.

### `test_compose_opts_in_and_kubernetes_does_not` — does it fail if a future manifest sets the flag?

For the likely edit, yes: it reads `deploy/k8s/base/fleet-api.yaml` and globs
`deploy/k8s/overlays/**/*.yaml`, so adding `FLEET_ALLOW_DEV_WRITES` to the base
Deployment or to any overlay patch fails it. F3's seam note that "this constrains
Wave 2" is accurate and is the right thing to have flagged.

Three holes, none of which I would block on, all worth recording:

* `rglob("*.yaml")` misses `*.yml`.
* It misses `*.env` — an overlay `secretGenerator`/`configMapGenerator` sourced from
  `secret.env` is a *legitimate* place to set a `FLEET_*` variable and would pass.
  (I did not read those files; guardrail 3. A path-only glob assertion would not need to
  print contents.)
* In `base/` it reads only `fleet-api.yaml`; a base ConfigMap would pass.

Suggested (non-blocking) tightening: glob `deploy/k8s/**/*.{yaml,yml,env}` and assert
the string is absent from all of them.

Also: `.env.example:30` documents `FLEET_ALLOW_DEV_IDENTITY` but not the new
`FLEET_ALLOW_DEV_WRITES`, even though `docker-compose.yml:193` reads
`${FLEET_ALLOW_DEV_WRITES:-true}`. That file is A4's; record it so the one knob that
turns the demo's CSRF path off is discoverable.

**On the user's choice of an opt-in flag:** it is the right shape. The bare gate was
correct and 404'd the documented walkthrough; a flag that is `False` by default, read in
one place, scoped to one route, blind to the role, and that becomes dead code the moment
P3 sets `verified=True`, is a smaller concession than relaxing `verified` itself would
have been. The settings comment states what accepting it costs in the specific terms of
the attack, which is the standard the rest of this repo sets.

---

## A-204 — statement timeout, pool size, 503, window → **APPROVE**

Every claim measured against a live database rather than inferred:

```
server-side statement_timeout = [{'statement_timeout': '5s'}]
pg_sleep(30) -> _Unavailable after 5.00s (cause QueryCanceled)
```

and with the database unreachable:

```
WARNING "database unavailable" statement=vehicles error="PoolTimeout: couldn't get a connection after 5.00 sec"
E  GET /api/v1/vehicles  ->  503  hdrs={'retry-after': '5'}  '{"detail":"database unavailable, retry shortly"}'
```

So: the libpq `options=-c statement_timeout=5000` is accepted and in force on pooled
connections (`SHOW statement_timeout` → `5s`); `QueryCanceled` is indeed an
`OperationalError` and lands on the 503 path; the pool-acquire bound is 5 s, not 30 s;
and the 503 carries `Retry-After`, matching ingest's contract. `db_pool_max` is 10.
`?hours=24` now returns `window_hours: 6.0` with `bucket_seconds: 11`.

Two notes, neither blocking:

* `_fetch` catches `OperationalError` broadly, so a *permanent* misconfiguration (wrong
  password, wrong host) is now reported as a retryable 503 rather than a 500. For a
  readiness-gated service that is arguably the right answer, but a persistent 503 is the
  one failure that will look transient when it is not. The `log.warning` carries the
  driver's message, so the information is not lost.
* **Cross-team (B1):** `fleet-api.yaml:97-102` sets no `timeoutSeconds` on the
  readinessProbe, so it defaults to **1 s**, while `/readyz` can now take up to 5 s to
  answer 503. The pod still goes NotReady — the outcome is correct — but the probe
  will record a timeout instead of collecting the `{"status":"no database"}` body or the
  `"not ready"` log line, which is half of what A-207 restored. Suggest
  `timeoutSeconds: 6` on the readinessProbe.

---

## A-205 — the `FLEET` window → **CHANGES REQUESTED**

### The performance fix is right and is well pinned

`queries.py:69` is `WHERE r.ts > now() - make_interval(secs => %(stale_s)s)`, threaded
from `main.py:233-245` `_stale()` at all four call sites (`:335, 345, 358, 408`), and
SUMMARY's `online` uses the same parameter. 20× less of the hypertable touched by the
default view, for one parameter. `test_the_fleet_window_is_the_configured_staleness_not_a_literal`
pins both statements to the exact parameter and forbids `INTERVAL '` in `FLEET`, so
"just widen it a bit" can no longer be a one-character unreviewed change.

### The reshaped `test_readings_queries_are_time_bounded` is better than what it replaced

The old form asserted `"INTERVAL" in queries.FLEET`, which the fix had to delete to
land — a test that fails when the defect is fixed. The new form parametrizes over
`READING_STATEMENTS` and asserts
`sql.count("r.ts > now() -") == sql.count("FROM readings")`.

Can it still catch a genuinely unbounded hypertable scan? **Yes, and strictly better
than the old one.** Adding a second unbounded `FROM readings` to SUMMARY makes it 2 vs 1
and fails; the old `"INTERVAL" in FLEET` could not have noticed, since SUMMARY's first
bound would have satisfied the grep. Its failure modes are all in the safe direction: a
scan aliased anything other than `r`, or bounded by a parameterised timestamp rather than
`now() - …`, fails the test while being correct. The one way it could be fooled is a
*comment* containing the string `r.ts > now() -` inflating the count — cheap to close
with `sql.split("--")` stripping if anyone cares, not worth blocking on.

**Can coverage silently drop a statement? No — and this is the best part of the change.**
`test_statement_list_is_exhaustive` asserts
`declared - {"READYZ"} == set(VEHICLE_STATEMENTS)` where `declared` is every public
uppercase `str` in `queries.py`. Equality, not containment, so neither adding a new
statement without listing it nor deleting a name from `VEHICLE_STATEMENTS` can pass.
`MIN_WINDOW_HOURS` is correctly excluded by the `isinstance(..., str)` filter. That
closes the Phase 1 gap "today a new statement can be added without being tested".

### Required change — the narrowing is **not** output-identical, and it is undeclared

A-205 said "identical output". F3 repeated it, in the report ("20× less I/O, identical
output") and in the code comment it left behind:

> `queries.py:62-65` — "A 15-minute window therefore scanned ~20x more of the
> hypertable than it could possibly change the output with."

**That is false, and I was wrong in Phase 1 to claim it.** `last_seen` is
`max(l.ts)` over the `latest` CTE and `metrics` is a `jsonb_object_agg` over the same
CTE, so narrowing the CTE's window narrows both. Measured directly — `sim-car-3` is owner
A's and its newest reading is 5 minutes old:

```
    window    | rows_in_latest |           last_seen
--------------+----------------+-------------------------------
 15 min (old) |              6 | 2026-11-19 03:44:10.838998+00
 45 s (new)   |              0 |
```

and through the real API:

```
GET /api/v1/vehicles/sim-car-3 as owner A
  200 {"vehicle_id": "sim-car-3", "status": "offline", "last_seen": null, "metrics": {}}
```

The status chip is unchanged — `offline` either way, which is what my Phase 1 reasoning
actually established — but the response body changed for every vehicle whose last
reading is between 45 s and 15 minutes old. In the browser that is
`ago(null)` → **"never"** on the fleet card and `last reading never` on the detail
header, for a car that was in fact seen five minutes ago, plus every gauge and readout
falling to `—`. It is a false statement rendered to the user, and it is the one class of
vehicle an operator is most likely to be looking at.

> **Required — one of:**
>
> **(a) Preferred: keep the narrow window and recover `last_seen` exactly.** Source it
> from a per-vehicle index seek instead of a time-range scan, e.g. in `FLEET` add
> `LEFT JOIN LATERAL (SELECT max(r2.ts) AS last_seen FROM readings r2
> WHERE r2.vehicle_id = s.vehicle_id) ls ON true` and select `ls.last_seen`.
> `readings_vehicle_ts (vehicle_id, ts DESC)` (`001_init.sql:53`) makes that one
> backward index probe per *scoped* vehicle — 25 probes for an owner, 50 for admin —
> which is cheaper than the 15-minute scan it replaces **and** exact with no window at
> all. `metrics` stays bounded at `stale_s`, which is the part that was genuinely
> waste. This keeps A-205's 20× win and removes the regression.
>
> **(b) Or accept it and stop claiming otherwise:** correct `queries.py:62-65` and the
> docstring of `test_the_fleet_window_is_the_configured_staleness_not_a_literal` to say
> that the output *does* change and how; add it to F3's declared behaviour-change list;
> and change `ago()`'s null case (`app.js:57`) from `'never'` to wording that is not a
> false assertion (`'no recent data'`). A test should pin whichever semantics is chosen,
> because right now nothing covers `last_seen` at all.

A-205(b)–(d) from Phase 1 (memoise SUMMARY, `readings_1m`, raise the poll rates) are not
implemented and were not claimed; (c) is A2's slice. Fine as deferred.

---

## A-206 — `open(wait=False)` → **APPROVE**

`main.py:88` is `await _pool.open(wait=False)` and the comment now explains why, rather
than contradicting the comment four lines above it. Verified by running lifespan against
an unreachable database:

```
INFO "database pool open (connections are established lazily)"
lifespan: lifespan.startup.complete
```

Startup completes; uvicorn would not exit; readiness gates traffic. That is A-206's
`Verify:` step, minus the `docker compose stop` the guardrails forbid.
`test_the_pool_does_not_make_startup_depend_on_the_database` asserts both the positive
(`open(wait=False)`) and the negative (`wait=True` absent), which is the right pair.

I did not observe `/readyz` → 503 directly (my no-database probe did not call it); with
a database present it returned `200 {"status":"ok"}`. The 503 path is
`except Exception` around `_fetch`, and `_fetch` was observed raising `_Unavailable`
with no database, so the path is sound by composition — see the B1 `timeoutSeconds`
note under A-204.

---

## A-207 — every 5xx invisible to metrics and logs → **APPROVE**

### The open question is now closed, and the answer is "the fallback was unnecessary but correct"

F3 could not confirm `scope["route"]` and wrote a three-source fallback against the
possibility that it is absent. The image settles it:

```
starlette 0.41.3 | fastapi 0.115.6

# starlette/routing.py — Route.matches:
    child_scope = {"endpoint": self.endpoint, "path_params": path_params}      # no "route"

# fastapi/routing.py:424 and :591 — APIRoute.matches / APIWebSocketRoute.matches:
    match, child_scope = super().matches(scope)
    if match != Match.NONE:
        child_scope["route"] = self
```

So **Starlette alone does not set it; FastAPI does**, for both FULL and PARTIAL matches,
and `Router.app` does `scope.update(child_scope)` on the *same* dict
`BaseHTTPMiddleware` holds — which is exactly the mechanism `_route_label`'s docstring
describes. The primary source works, `.path` is the route template, and the fallback is
genuine insurance rather than the live path. F3's instinct to distrust a single scope key
was right for the wrong reason: the key is a FastAPI guarantee, not a Starlette one, so a
hypothetical move to a bare Starlette router *would* have silently collapsed every
series.

### The cardinality hazard is genuinely avoided

Measured label values from the real middleware, after driving matched routes, an
unmatched path, a 405, a 401, a 503 and a forced 500:

```
fleet_api_requests_total{route="/api/v1/vehicles",status="401"} 2.0
fleet_api_requests_total{route="/api/v1/vehicles",status="405"} 1.0
fleet_api_requests_total{route="/api/v1/vehicles",status="503"} 1.0
fleet_api_requests_total{route="/api/v1/vehicles",status="500"} 1.0
fleet_api_requests_total{route="/api/v1/vehicles/{vehicle_id}",status="404"} 1.0
fleet_api_requests_total{route="/api/v1/vehicles/{vehicle_id}/series",status="404"} 1.0
fleet_api_requests_total{route="/api/v1/alerts/{alert_id}/ack",status="404"} 4.0
fleet_api_requests_total{route="/healthz",status="200"} 1.0
fleet_api_requests_total{route="unmatched",status="404"} 1.0
```

`GET /no/such/path/x9` produced `route="unmatched"`, not the path — so a scanner mints no
series. The label domain is route templates ∪ endpoint names ∪ `{"unmatched"}`, which is
bounded by the source file. The forced 500 (`RuntimeError` raised inside a route) was
counted by the middleware's `except` and then shaped and logged by `_unhandled`:

```
ERROR "unhandled error" route=/api/v1/vehicles error="RuntimeError: forced"
   -> 500 {"detail":"internal error"} | reraised: RuntimeError: forced
```

The re-raise is correct: Starlette's `ServerErrorMiddleware` always re-raises after
sending, so uvicorn logs it too. And the middleware ordering claim in the comment is
right — Starlette builds
`[ServerErrorMiddleware] + user_middleware + [ExceptionMiddleware]`, so `_Unauthorized`
and `_Unavailable` (ExceptionMiddleware, inner) are seen as *responses* by the counter,
while a bare `Exception` (ServerErrorMiddleware, outer) passes through it as an
exception. Both halves were observed. `--no-access-log` is gone from
`Dockerfile:39`, with a comment explaining the asymmetry against ingest-api.

`test_every_response_is_counted_including_the_ones_no_route_returns` asserts no
`REQUESTS.labels` call survives outside the middleware's line span, which is the
assertion that actually prevents the regression.

Cosmetic note: the `statement` label is really a *call-site* name —
`vehicles`, `vehicle` and the `series` existence check all run `FLEET`, and `ack` covers
both `ACK` and `ACK_LOOKUP`. The `_fetch` docstring says so, so nobody is misled, but
"statement" is not literally true either.

---

## `QUERY_SECONDS` label rename `route` → `statement` → **SAFE**

Independently re-grepped rather than taken on trust. Across the whole repo, the only
match for `fleet_api_query_duration_seconds` or `fleet_api_requests_total` outside
`main.py` is a stale `services/fleet-api/app/__pycache__/main.cpython-314.pyc`. There is
one Grafana dashboard (`deploy/grafana/dashboards/fleet-overview.json`) and it does not
reference `fleet_api` at all; there is no Prometheus deployment, no `ServiceMonitor`, no
alert rule and no recording rule anywhere in `deploy/`. Both label changes
(behaviour changes #2 and #3) are unobservable today. Renaming now rather than
documenting a wrong name is the right call, and the comment at `main.py:42-50` records
why so the next person does not "fix" it back.

---

## A-208 — a numeric input laundered through a string into a SQL interval → **APPROVE**

### F3's premise, independently confirmed

Same image, my own run, reaching the same conclusion — **two independent confirmations**:

```
 stale_same |     tiny_ok
------------+-----------------
 t          | 00:00:00.000036

ERROR:  invalid input syntax for type interval: "3.6e-05 seconds"
```

i.e. `now() - make_interval(secs => 45.0) = now() - INTERVAL '45 seconds'` → true;
`make_interval(secs => 3.6e-05)` → `00:00:00.000036`; the text cast errors. The
`_stale()` conversion is output-identical to the literal it replaced **for SUMMARY's
`online` subquery**, which was the only other `::interval` site. (FLEET's change is a
replacement of a *different* literal — 15 minutes → `stale_s` — and that one is a
deliberate narrowing, not an identity-preserving conversion; see A-205.)

### Beyond F3's check: the statements were executed with bound parameters

F3 verified `make_interval` with literals in `psql`. The remaining question —
does `make_interval(secs => %(x)s)` *bind* correctly through psycopg, and does
`time_bucket(make_interval(...), ts)` plan — was unanswered. I ran all seven statements
through the real `_fetch` against the seeded database. All parse and execute, and the
original defect is closed where it was filed:

```
GET /api/v1/vehicles/sim-car-1/series?hours=1e-8&metric=speed
   -> 200 {"bucket_seconds": 1, "window_hours": 0.016666666666666666}  points: 19
GET …?hours=24&metric=speed&metric=coolant_temp
   -> 200 {"bucket_seconds": 11, "window_hours": 6.0}
```

A-208's `Verify:` line said "currently 500, expect 200". It is 200.

`series_window` living in `queries.py` is the right call for the stated reason — that
module imports only `math`, so `test_tiny_hours_does_not_produce_an_exponent_interval`
(parametrized over `1e-8, 1e-12, 1e-4, 1/60, 0.5`),
`test_series_window_is_clamped_to_max_window_hours` and
`test_the_bucket_is_ceiled_not_rounded` all execute in the dependency-free CI. The
response types are preserved (`int(bucket_seconds)`, float `window_hours`), and the UI
reads neither `window_hours` nor `units` (grepped), so the `?hours=24 → 6` change breaks
no consumer.

### Does `test_no_statement_builds_an_interval_out_of_text` cover every statement?

**Every statement, yes — but not every interval.** It is parametrized over
`VEHICLE_STATEMENTS`, and `test_statement_list_is_exhaustive` proves that list is the
complete set minus `READYZ`, so no statement can escape it. What it asserts is only
`"::interval" not in sql`. `SUMMARY`'s `readings_last_minute` still reads
`now() - INTERVAL '1 minute'` (`queries.py:231`), which is a literal, not a cast of a
bound string — harmless, unreachable by caller input, and it passes.

That is defensible against the *second* sentence of convention #3 ("not one of them is a
string cast with `::interval`") but it contradicts the *first* ("**Every** interval is
built by `make_interval(secs => …)` from a number"), and the convention's own closing
argument is "the next person to add an interval will copy whatever is here" — which is
precisely the argument for converting the one remaining literal. Non-blocking, but worth
tidying: either make it `make_interval(secs => 60)` and extend the test to forbid
`\bINTERVAL\s*'` module-wide, or soften the docstring's first sentence to match what is
enforced.

---

## A-209 — CSP on both configs → **APPROVE**

### The nginx semantics claim is correct, and I verified it rather than citing the docs

`add_header` inheritance is all-or-nothing per level ("inherited from the previous
configuration level if and only if there are no `add_header` directives defined on the
current level"), so re-declaring a set inside `location /grafana/` is the correct
construct. Measured with the real gateway config and two stub upstreams on a throwaway
network:

```
########## /grafana/ ##########
Cache-Control: no-cache
X-Content-Type-Options: nosniff
X-Frame-Options: SAMEORIGIN
Content-Security-Policy: frame-ancestors 'self'

########## /api/v1/vehicles ##########
X-Frame-Options: SAMEORIGIN
Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'
```

One CSP header on the Grafana path, not two — the app policy is neither inherited nor
duplicated, so Grafana's inline bootstrap script is not blocked and the embedded panel
will render. The hazard F3 found is real and the handling is right. Crucially, every
header the gateway sets at server level (`Cache-Control`,
`X-Content-Type-Options`, `X-Frame-Options`, `Content-Security-Policy`) is re-declared
inside the block, so discarding the inherited set drops nothing silently —
`test_the_grafana_proxy_does_not_get_the_app_csp` pins both halves, including that
negative.

The cluster config was checked the same way, served from the real `public/`:

```
nginx: configuration file /etc/nginx/nginx.conf test is successful
# GET /, GET /app.js, GET /nope (SPA fallback):
Server: nginx
Referrer-Policy: same-origin
X-Frame-Options: SAMEORIGIN
Content-Security-Policy: default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'
```

No `location` in either file declares an `add_header`, except the gateway's
`/grafana/`, so the app policy reaches every app response including the `try_files`
fallback. `server_tokens off` is in both — `Server: nginx` with no version.
`frame-ancestors 'self'` is the directive the old backwards comment was reaching for and
the comment is now corrected rather than deleted.

The CSP contents are right for this app: `'unsafe-inline'` is confined to `style-src`
(the `style="width:…%"` gauge bars at `app.js:224,234`), `img-src 'self' data:` matches
the inline SVG favicon, `script-src` has neither `'unsafe-inline'` nor `'unsafe-eval'`,
and `test_the_csp_admits_everything_the_app_actually_loads` ties each admitted source to
the construct in `public/` that needs it *and* asserts the negatives (no inline
`<script>`, no `on*=` handlers, no absolute `fetch(`, no `url(http…)`/`@import` in the
stylesheet). `test_the_two_configs_cannot_drift_apart` asserts the two app policies are
byte-identical, which is the right expression of §4 rule 2.

### Does the cluster need no equivalent? Correct for the hazard, incomplete for the protection

`deploy/k8s/base/ingress.yaml:64-70` is `path: /grafana`, `pathType: Prefix`, backend
`service: grafana`, and ingress-nginx matches longest-prefix, so the web-ui pod never
sees Grafana's responses in the cluster. F3's claim is right: **no equivalent block is
needed there, and adding one would do nothing.**

The corollary the report does not draw: Grafana in the cluster therefore receives no
`frame-ancestors` from anywhere, and `grafana.yaml:64` sets
`GF_SECURITY_ALLOW_EMBEDDING` with no `GF_SECURITY_CONTENT_SECURITY_POLICY`, so
**Grafana is framable by any origin in Kubernetes.** The A-224 pairing F3 claims to have
delivered exists in Compose only. `ingress.yaml` is B2's and `grafana.yaml` is B3's, so
this is not a change F3 could make — record it as a cross-team gap. The fix is an
ingress `configuration-snippet` on the `/grafana` path, or Grafana's own CSP setting
with a `frame-ancestors` template.

Still open from my Phase 1 A-222 (LOW, not under re-review, same file): the gateway
still sets no `Referrer-Policy` while `nginx.conf:34` does, and `location /api/` still
has a trailing slash so a request to exactly `/api` falls through to `try_files`.

No browser-level check was possible (guardrail 4 forbids `fc.sh up`), so `frame-src`
and the actual rendering of the framed panel remain unexercised; the header curls and
the mechanical source assertions are the best available substitute, and F3 says so.

---

## A-210 — a working default database credential in the settings module → **APPROVE**

`settings.py:23-29` is `db_dsn: str` with no default and a comment giving both reasons
(committed credential, silent fallback). Both deployment paths already inject it. I
could not import `app.main` in the container without `FLEET_DB_DSN` — the requirement is
real, not decorative. Tests: `test_db_dsn_is_required` (asserts the raised error names
`db_dsn`) and `test_no_settings_default_contains_a_credential`, which regexes every
non-comment line in the module for `= "scheme://…@"` — that second one is the better
test, because it survives the field being renamed.

Per guardrail 3 I have not reproduced the old literal anywhere. Two parts of A-210's fix
are still outstanding and are not F3's: the literal remains in git history, and
`gitleaks` is not in CI (`.github/workflows/ci.yml` is A4's). Record as a gap.

---

## The inherited mid-edit breakage — `_ok` / `_not_found` arity → **APPROVE**

F3 inherited a working tree in which `_ok(route, payload)` → `_ok(payload)` and
`_not_found(route, detail)` → `_not_found(detail)` had been applied to the definitions
and to the call sites only as far as `get_series`, leaving `/trips`, `/alerts` and `/ack`
raising `TypeError` on every call — three of seven API routes. That is consistent with
the diff: `main.py` shows the two-argument call sites being removed at `:448, :468, :506,
:515, :522, :523`.

Final state is consistent: `_ok` has 8 call sites and `_not_found` 4, all single-argument
(`grep -c "_ok("` = 9 including the definition; `_not_found` call sites at `:361, :411,
:506, :522`). More to the point, **the three formerly-broken routes were executed**
against the real database and returned real payloads, so the `TypeError` is gone in fact:

```
GET /vehicles/sim-car-0/trips  as admin   200  rows=1
GET /alerts?vehicle_id=sim-car-0  as admin 200  [{"alert_id":1,...}]
POST /alerts/2/ack  (flag on)              200  {"alert_id":2,...}
```

`test_response_helpers_are_called_with_their_declared_arity` compares
`len(fn.args.args)` against `len(call.args)` for every call of each helper in the module
AST, so re-introducing a stale `_ok('trips', rows)` fails immediately. It would not
catch a keyword-argument call or the same mistake in a *third* helper added later;
generalising it to every module-level function whose name starts with `_` would be
cheap. Non-blocking — this is already the one assertion the repo most lacked, given
there is no linter and CI cannot import `main.py`.

The CRLF incident F3 self-reports is confirmed clean: `git diff --stat` and
`git diff --stat --ignore-cr-at-eol` agree on every file in this slice, so no line-ending
noise is hiding anything.

---

## The missing testcontainers §8.1 contract pair — **record as a gap, do not block**

F3 calls this the largest remaining gap in the slice and that is the right assessment.
I can now put a bound on what the gap costs, because I ran the pair myself against
TimescaleDB 2.17.2-pg16 with migrations 001–003 and two seeded owners:

```
== §8.1 contract pair: owner A asking about owner B's sim-car-0 ==
  GET /vehicles/sim-car-0          as owner A   404  '{"detail":"no vehicle \'sim-car-0\'"}'
  GET /vehicles/sim-car-0          as admin     200
  GET /vehicles/sim-car-0/series   as owner A   404  '{"detail":"no vehicle \'sim-car-0\'"}'
  GET /vehicles/sim-car-0/series   as admin     200
  GET /vehicles/sim-car-0/trips    as owner A   200  '[]'          <- A-217, known LOW, unfixed
  GET /vehicles/sim-car-0/trips    as admin     200  rows=1
  GET /alerts?vehicle_id=sim-car-0 as owner A   200  '[]'
  GET /alerts?vehicle_id=sim-car-0 as admin     200  [{"alert_id":1,"vehicle_id":"sim-car-0",...}]
  leak check: 'OWNER_B_SECRET' in owner A's body -> False
  /vehicles as owner A: 25 rows, 25 odd-numbered
  /vehicles as owner B: 25 rows,  0 odd-numbered
  /vehicles as admin  : 50 rows, 25 odd-numbered
  /summary owner A: vehicles=25 open_alerts=1 | admin: vehicles=50 open_alerts=2
```

So the authorization model **holds live on every path I could exercise**, including the
ACK two-step and the detail JSONB that A-212 is about. The missing test is therefore a
*regression* risk rather than a live defect, which is why I would not hold the wave for
it — but it is the test the plan calls "the regression test for the entire authorization
model" and tells you to write first, and nothing in the 300 proves the predicate
*works*; `test_every_vehicle_touching_statement_carries_the_scope_predicate` only proves
it is *present*. The one contract inconsistency the run surfaced is A-217, confirmed
live: `/trips` answers `200 []` where `/vehicles/{id}` and `/series` answer 404.

> **Lead decision:** assign the §8.1 pair (plus
> `test_ack_predicate_requires_the_vehicles_join`, the one that deletes the join from a
> copy of the statement and asserts the bypass appears) to Wave 2 with testcontainers,
> and decide A-217 with it, since the two share the matrix.

---

## The five declared behaviour changes

| # | Change | Verdict |
|---|---|---|
| 1 | ack gated on `Caller.verified`, relaxed by `FLEET_ALLOW_DEV_WRITES` (default `False`, Compose only) | **Acceptable as implemented.** Measured: no role substitutes, the scope predicate still applies on top, the gate precedes any SQL, the refusal is an indistinguishable 404 |
| 2 | `fleet_api_requests_total{route=}` short names → route templates | **Acceptable and accurately described.** Confirmed `/api/v1/alerts/{alert_id}/ack` etc. are what is emitted; no consumer exists |
| 3 | `fleet_api_query_duration_seconds` label `route` → `statement` | **Safe.** Re-grepped; zero consumers in the repo |
| 4 | 503+`Retry-After` new on every `/api` route; `?hours=24` → `window_hours: 6`; `?hours=1e-8` → 200; access log on | **Acceptable.** `window_hours` is a response-body change under guardrail 6, correctly declared, and the UI reads neither `window_hours` nor `units` — verified by grep. All four measured |
| 5 | `owner` loses the Grafana section **and** the header nav link | **Correct, and the extension past A-201's literal wording is right.** The nav link opened the identical unscoped dashboard; leaving it would have reproduced the finding exactly. See A-201 for the test hole |

**One undeclared behaviour change, which should be on this list:** the A-205 narrowing
changes `last_seen` and `metrics` in `/vehicles` and `/vehicles/{id}` for any vehicle
stale between 45 s and 15 minutes. See A-205.

---

## Consolidated CHANGES REQUESTED

1. **A-201** — assert the nav-link fix is *wired*: `syncGrafanaNav()` is called from
   `route()`, and `.hidden` still resolves to `display:none` in `styles.css`. Today
   deleting either re-opens the owner's path to the unscoped dashboard with 300/300 green.
2. **A-201** — pin the duplicated role literal: assert the role strings compared against
   `state.role` in `app.js` equal `identity.SCOPED_ROLES`, so a scoped role added in P3
   cannot silently skip the browser-side gate.
3. **A-205** — either recover `last_seen` exactly with a `LATERAL max(ts)` per scoped
   vehicle (preferred: cheaper than the 15-minute scan *and* exact), or correct
   `queries.py:62-65`, the test docstring and `ago()`'s `'never'` case and declare the
   change. The current state ships a user-visible regression under a comment asserting
   there is none.

## Recorded gaps (not F3's to fix — lead to assign)

* **A-201 parts (2)–(4)** — dashboard owner predicates, filtered `vehicle` variable,
  read-only datasource role, anonymous `Viewer` instead of `Admin`. `deploy/grafana/**`
  and `grafana.yaml` are untouched; the CRITICAL is mitigated at the browser, not
  resolved. **B3 / Wave 2.**
* **§8.1 testcontainers contract pair** plus `test_ack_predicate_requires_the_vehicles_join`,
  and A-217's `/trips` inconsistency decided alongside it. **Wave 2.**
* **Grafana is framable by any origin in the cluster** — `frame-ancestors` is delivered
  in Compose only, because the Ingress bypasses our nginx. **B2 `ingress.yaml` / B3
  `grafana.yaml`.**
* **`readinessProbe` has no `timeoutSeconds`** (defaults to 1 s) while `/readyz` can now
  take 5 s; suggest 6. **B1 `fleet-api.yaml`.**
* **`.env.example` does not document `FLEET_ALLOW_DEV_WRITES`**, and `gitleaks` is still
  absent from CI (A-210's second half). **A4.**
* Non-blocking tidies: widen `test_compose_opts_in_and_kubernetes_does_not` to
  `**/*.{yaml,yml,env}`; convert `SUMMARY`'s last `INTERVAL '1 minute'` or soften
  convention #3's first sentence; generalise the arity test beyond `_ok`/`_not_found`.

---

# Round 2 — re-review of F3's response

Suite: `python -m pytest tests/ -q` -> **386 passed, 5 skipped in 4.32s** (300 at round 1;
the delta includes other agents' wave-1 tests). No test deleted.

| Round-1 item | Round-2 verdict |
|---|---|
| **A-201** hole (a)+(b): nav fix untested | **APPROVE** |
| **A-201** item 2: role literals vs `SCOPED_ROLES` | **APPROVE** |
| **A-205**: `last_seen` regression | **APPROVE** — correctness verified end to end |
| Tripwire reshape (`_is_bounded`) | **APPROVE** — narrow enough |
| Convention #2 -> "bounded by time **or** by vehicle" | **SOUND** — endorse |
| `SUMMARY` `INTERVAL '1 minute'` -> `make_interval(secs => 60)` | **APPROVE** |
| Widened `test_compose_opts_in_and_kubernetes_does_not` | **APPROVE** |
| Residual: `metrics` `{}` while `last_seen` exact | **CONFIRMED as intended** |

Nothing is CHANGES REQUESTED. One documentation-only required follow-up, below, which I
do **not** think should hold the wave.

## A-205 — the fix is correct, and verified at the API rather than in the SQL

Ran the shipped statement through the real app against a 7-day, 85-chunk hypertable
(2-hour chunks per migration 004) seeded to put one vehicle in each state:

```
GET /api/v1/vehicles as owner A -> 200, 25 rows   (the lateral neither drops nor duplicates)
  vehicle     status    last_seen                          metrics
  sim-car-1   offline   2026-11-19T14:33:43.390176+00:00   {}
  sim-car-7   offline   2026-11-19T14:29:41.390176+00:00   {}     <- 4 min stale: the residual
  sim-car-3   offline   2026-11-12T15:31:37.705036+00:00   {}     <- 7 days dark; round 1 gave null
  sim-car-5   offline   None                               {}     <- never reported, still on the grid
```

* `last_seen` is **exact in every case**, including the 7-day-dark vehicle that round 1
  rendered as `null` -> `"never"`. This matches the three-way F3 reports.
* `sim-car-5` (no readings at all) is still present — the `ON true` claim holds, and an
  aggregate with no `GROUP BY` returns exactly one row, so the join cannot change
  cardinality. The 25-row count confirms it.
* `make_interval(secs => 60)` is equivalent to `INTERVAL '1 minute'` (`-> t`). Convention
  #3 now has no counter-example, which closes my round-1 note.

### The residual gauge behaviour — confirmed, and it is what I intended

`metrics` is `{}` for a vehicle stale beyond `stale_after_seconds`, so the card reads
"offline / 4m ago" with every gauge em-dashed. **That is option (a) as I wrote it**
("`metrics` stays bounded at `stale_s`, which is the part that was genuinely waste") and
I endorse it:

* nothing on the card is false any more. Round 1's defect was a *false* statement
  ("never" for a car seen 5 minutes ago); this is an *absent* one, which is the right
  failure mode for a value the system is simultaneously labelling `offline`.
* the last-known values are not lost from the product — `SERIES` has its own window
  (1 hour by default, independent of `stale_s`), so the detail view's charts still show
  what the car was doing when it went dark. Only the grid tile goes blank.

## The chunk measurement — a real finding, and it does not change the verdict

F3 claimed the *shape*: "a single backward index probe per scoped vehicle — 25 for an
owner, 50 for admin". **Measured on an 85-chunk hypertable, that is true only for a
vehicle that is currently reporting.** `max(ts)` becomes `Limit -> ChunkAppend` with
ordered append, which walks chunks newest-first and stops at the first row:

```
last_seen lateral, EXPLAIN (ANALYZE, BUFFERS), 85 chunks:
  sim-car-1  reporting now     Buffers: shared hit=2    (chunk 85 hit; other 84 "never executed")
  sim-car-3  dark for 7 days   Buffers: shared hit=86   (every chunk probed back to the one with a row)
  sim-car-5  never reported    Buffers: shared hit=85   (exhausts the hypertable to return NULL)
```

So the cost is **O(chunks between now and that vehicle's last reading)**, not O(1), and it
is worst for exactly the population an operator looks at when something is wrong.

Whether that matters is settled by comparing the whole statement against the form it
replaced, at both ends of the curve (owner A, 25 vehicles):

| Fleet state | Round 2 (lateral) | Original (15-min window, `max(l.ts)`) |
|---|---|---|
| **healthy** — all 25 reporting 3 metrics at 1 Hz (67,356 rows in window) | `hit=10,007`, **8.574 ms** | `hit=44,367`, **62.116 ms** |
| **pathological** — 24 of 25 dark (almost nothing in window) | `hit=10,007`, **7.880 ms** | `hit=62`, **0.677 ms** |

The round-2 total is **the same in both runs**, which is the real story: F3's form has a
*flat* cost set by chunk count, while the original's scales with the live data rate. At
the plan's actual load (10 metrics, not 3) the original's healthy-fleet scan is ~3.3x
worse again — ~148,000 rows per poll, per open tab, on the default view — while the
lateral is unchanged. **F3's form is the right trade** across the entire range the
product actually operates in, and the degenerate case it loses is bounded: migration 004
sets `chunk_time_interval => INTERVAL '2 hours'` with `add_retention_policy('readings',
INTERVAL '7 days')`, so the chunk count has a hard ceiling of ~85 and ~8 ms cannot grow.

**Required follow-up (documentation only, non-blocking).** Two claims now in the tree are
false as measured, and they are the kind that produce the opposite mistake later:

* `queries.py` on the lateral — "a single backward index probe per *scoped* vehicle —
  25 for an owner, 50 for admin" and "A lateral `max(ts)` is not a compromise between
  exact and cheap; it is both". Measured: up to one probe *per chunk* per vehicle (2 -> 86).
* convention #2 — "Its cost is set by how many vehicles the caller may see, not by how
  much history exists." Measured: by vehicles x chunks, and chunk count *is* a function
  of retained history.

> Replace with the measured statement: cost is one index probe per chunk per scoped
> vehicle, terminating at that vehicle's newest reading — 2 buffers for a reporting car,
> ~85 for a dark one — bounded by `readings`' chunk count, i.e. by 004's
> `chunk_time_interval` x retention. **And record the coupling**: halving
> `chunk_time_interval` or raising `readings` retention multiplies the default view's
> cost linearly. Nothing in the tree currently connects A2's migration to A3's default
> view, and the next person to tune either will not know.

This is a comment edit, not a code change — no cheap in-slice alternative exists
(`readings_1m` is A2's, a `vehicles.last_seen` column is a schema change) — and I would
land the fix and file the comment rather than spend round 3 on it.

## The tripwire reshape — narrow enough

`_is_bounded(before, after)` accepts a scan on three grounds: a time bound
(`\.ts\s*>\s*now\(\)\s*-`), a correlated-LATERAL per-vehicle probe, or a pin to
`%(vehicle_id)s`. Checked against the ways it could be fooled:

* **The cross-fleet join F3's first pass would have accepted.** `JOIN scoped s ON
  r.vehicle_id = s.vehicle_id` with no time bound: `_VEHICLE_PROBE` requires the equality
  to be a `WHERE`, and `_LATERAL` requires an *unclosed* `LATERAL (` between the statement
  start and this `FROM readings` — the regex `LATERAL\s*\(\s*(?:[^()]|\([^()]*\))*$`
  anchors at the split point, so it asserts the scan is lexically inside the lateral's
  parens rather than merely that the word appears somewhere. A join has neither.
  **Fails, correctly.**
* **Per-scan, not per-statement.** `_readings_scans` splits on `FROM readings` and pairs
  each scan with its own `after` segment, so FLEET's and SUMMARY's two scans are judged
  separately. A new unbounded scan cannot hide behind an existing bound.
* **Comments.** `_strip_sql_comments` runs first, so a comment *discussing* a bound no
  longer satisfies the check — the hole I noted in round 1 is closed.
* **False positives all err safe.** A reversed equality, a correlated subquery without
  `LATERAL`, or a scan correlating to an outer alias other than `s` is rejected despite
  being correct. That is the right direction for a tripwire, and it forces one canonical
  shape, which for a four-statement file is a feature rather than a cost.

I could not construct a genuinely unbounded scan that passes. Approved.

**Convention #2 rewritten as "bounded by time *or* by vehicle" is sound.** The invariant
that actually matters is "no scan whose cost grows with history x fleet", and the old
rule was not that — it was a proxy that the `last_seen` regression proved can be
satisfied by a wrong answer and violated by a right one. Encoding the real invariant,
with the counter-example written down beside it, is better than either the old rule or no
rule. The one new thing it leans on is the index: `readings_vehicle_ts (vehicle_id, ts
DESC)` is what makes the vehicle branch cheap, and convention #2 should name it as a
dependency, so dropping that index reads as breaking the convention rather than just
slowing a query.

## A-201's two holes — both closed

`test_the_grafana_nav_link_is_withheld_from_owner` now asserts
`"syncGrafanaNav()" in _js_function(src, "route")` (my item (a)) and
`re.search(r"\.hidden\s*\{[^}]*display:\s*none", styles)` (my item (b)). F3's report that
deleting the call left the old test green and the new one failing matches my round-1
diagnosis exactly. `test_the_browser_side_role_gate_matches_the_servers_scoped_roles`
compares the `state.role === '...'` literals in `app.js` against `identity.SCOPED_ROLES`
by equality, so adding a scoped role server-side fails the suite until the browser learns
about it.

One residual, recorded not blocking: that test collects literals from the *whole file*,
and `renderError` also compares `state.role` to `'owner'`. So a P3 author who added
`state.role === 'viewer'` to `renderError` alone would satisfy it without updating
`grafanaSection`. The test's own docstring names the real fix — have `/api/v1/summary`
return `whole_fleet` and delete the duplicate — and correctly declines to make an
API-contract change inside a test. That remains the Wave-2 recommendation.

## The widened compose-glob test — approved, including the hole it declines to close

Now walks every `*.yaml`/`*.yml` under `deploy/k8s/` with a `scanned > 5` floor, so the
assertion cannot pass by matching nothing. **F3's decision not to assert on
`deploy/k8s/overlays/*/secret.env` is correct and I am not closing it either.** The hole
is irreducible: there is no way to assert on a file's contents without reading it, and
guardrail 3 forbids reading that file. Recording it in a comment where the next reader
sees it is the right disposition — strictly better than a test that quietly does not
cover the case. I did not read the file.

## Round-2 state of the earlier verdicts

A-202, A-203, A-204, A-206, A-207, A-208, A-209, A-210, the `_ok`/`_not_found` arity fix
and the `QUERY_SECONDS` rename are unchanged by this round and keep their round-1
verdicts. The recorded gaps from round 1 all still stand, unchanged and unaddressed
because none is in F3's slice: **A-201 parts (2)-(4)** (`deploy/grafana/**` and
`grafana.yaml` still untouched — the CRITICAL remains mitigated at the browser, not
resolved), the **§8.1 testcontainers pair**, **Grafana framable by any origin in the
cluster**, the **readinessProbe `timeoutSeconds`**, and **`.env.example` / `gitleaks`**.
One new cross-team note joins them: the `readings` chunk-interval x retention coupling to
the default view's cost, above (**A2 migration 004 / B2**).
