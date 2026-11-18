# findings-A3 — fleet-api, web-ui, authorization surface

Reviewer A3. Slice: `services/fleet-api/**`, `services/web-ui/**`,
`deploy/compose/web-ui-gateway.conf`. Baseline reproduced (62 passed). No lint/type signal.

## CRITICAL

### A-201 — the web UI embeds an unscoped Grafana dashboard on every owner's vehicle page
`services/web-ui/public/app.js:325-332`

The vehicle detail view embeds `/grafana/d/fc-fleet-overview` on *every* vehicle page including
for the `owner` role, and that dashboard is unscoped: `deploy/grafana/dashboards/
fleet-overview.json` panels 1–4 and 13 have no owner and no vehicle predicate at all
(`SELECT count(*) FROM alerts WHERE closed_at IS NULL`; panel 13 returns
`vehicle_id, kind, severity, detail::text` for the whole fleet), and the `vehicle` template
variable is `SELECT vehicle_id FROM vehicles` with no owner filter, so it enumerates every
vehicle ID in the database. Grafana is anonymous with `GF_AUTH_ANONYMOUS_ORG_ROLE: Admin`
(`grafana.yaml:58-60`) and its datasource authenticates as the application/owning role
(`timescaledb.yml:8,16`).

**Why it matters:** a complete, live, default-on bypass of the only authorization mechanism in
the system. An `owner` loading their own car's page renders, in the same viewport, a table of
every other owner's open alerts with `detail` JSONB, plus a picker listing every vehicle ID —
the exact existence disclosure §6.6's 404-not-403 rule exists to prevent, and `renderError`
(app.js:108-118) boasts about that rule on the same page. Because the datasource is the table
owner, anonymous Grafana Admin additionally means arbitrary SQL (including DML) against
`readings`/`alerts`/`vehicles` via Explore, so the `queries.py` predicate is not a boundary for
anyone who reaches the ingress. The iframe carries no `sandbox` and is same-origin, so the framed
Grafana can reach `window.parent`.

**Fix:** (1) in `app.js`, render the Grafana section only when `state.role !== 'owner'` — one
conditional around lines 325-332; (2) parameterise panels 1–4, 13 and the `vehicle` variable on
an owner predicate, or ship a separate `fc-owner-*` dashboard for scoped roles; (3) split the
read-only Grafana DB role that `timescaledb.yml:17-19` already defers to P3; (4) drop anonymous
`Admin` to anonymous `Viewer` — Viewer cannot edit panels or datasources and costs the Stage 0
exit criterion nothing.

**Verify:** `./fc.sh up`, open `#/vehicle/sim-car-1`, select `owner A`, read the embedded
"Open alerts" panel — it lists cars the API 404s for that same caller. Fixed when the panel is
absent for `owner` and the API's 404 is the only answer about those cars.

## HIGH

### A-202 — the flag that disables all authentication defaults to open
`services/fleet-api/app/settings.py:40`

`allow_dev_identity: bool = True`. The manifests and Compose both set it explicitly
(`fleet-api.yaml:87-88`, `docker-compose.yml:139`), so today it is redundant — which is the
problem: safety depends on config being present rather than on the default being safe.

**Why it matters:** any future deployment path that forgets the env var (a new overlay, a Helm
chart, a bare `docker run`, a developer reproducing an issue) silently gets zero authentication
instead of a hard 401. The settings docstring's own argument ("Setting this false makes every
request 401, which is what a deployment that has gained real auth should look like") is the case
for inverting the default.

**Fix:** `allow_dev_identity: bool = False`; leave the two explicit `"true"`s where they are.
Nothing in the current stack changes behaviour.

**Verify:** `FLEET_ALLOW_DEV_IDENTITY= python -m uvicorn app.main:app` then
`curl -o /dev/null -w '%{http_code}' localhost:8081/api/v1/vehicles` → expect 401, currently 200.

### A-203 — a credential-less request is authorized as admin, giving CSRF on the one write
`services/fleet-api/app/identity.py:80-81`

With dev identity on, *absent* headers fall back to `default_role = "admin"` (`settings.py:42`),
so a request carrying no credentials of any kind is authorized as admin over the whole fleet.
Two consequences the plan does not anticipate:

(a) **CSRF.** `POST /api/v1/alerts/{id}/ack` (`main.py:320-340`) needs no custom header, so a
cross-site `<form method="POST">` or bare `fetch` is a CORS-*simple* request: no preflight, no
CORSMiddleware needed, request delivered, ack commits. `alert_id` is a `BIGSERIAL`, so a loop
over 1..N from any page an operator visits mass-acknowledges every open alert in the fleet. The
attacker never needs to read a response.

(b) **Unauthenticated admin from inside the namespace.** `networkpolicy.yaml:249-252` allows
`podSelector: {}` → 8081 with the comment "The boundary is the role check, and it applies
identically on both paths" — but the role check is not a boundary for a header-less caller, so
`vehicle-sim` or grafana can `curl fleet-api:8081/api/v1/vehicles` and get the fleet.

The plan's stated mitigation (`settings.py:30-42`: "only tolerable because the cluster is
reachable solely through the SSH bastion tunnel") addresses neither vector — (a) is the operator's
own browser and (b) is inside the perimeter. `tests/unit/test_fleet_scope.py:49-54` asserts this
behaviour and defends it as "never a widening of scope, because the default is configuration
rather than caller input"; that reasoning does not hold, because what widens is the set of callers
who need no input at all.

**Fix:** either closes (a). (1) Gate the write on the already-existing-but-never-read
`Caller.verified` field (`identity.py:40`, set `False` at :86, consumed **nowhere** — confirmed by
grep): `if not who.verified: return _not_found(...)` in `ack_alert`, making the dev path
read-only. (2) Require both headers when dev identity is on — drop the `or default_role` fallback
so a missing role is 401; a mandatory custom header forces a CORS preflight the browser refuses
with no CORSMiddleware installed. Also restrict the fallback role to `owner` so the no-header
default is the *narrow* scope.

**Verify:** `curl -X POST -H 'Content-Type: application/x-www-form-urlencoded'
localhost:8081/api/v1/alerts/1/ack` with no `X-Fleet-*` headers — currently 200 and acked; after,
401/404 with `acked_at` unchanged. For (b): exec into any non-fleet-api pod and curl it (on
`kind`, not FABRIC).

### A-204 — no statement timeout, 4-connection pool, and a 24-hour unauthenticated query
`services/fleet-api/app/main.py:52-61,120-126`

No `statement_timeout`, no pool-acquire timeout override, `db_pool_max: int = 4`
(`settings.py:25`) against a UI that fans out five concurrent requests per detail poll
(`app.js:250-255` `Promise.all` of four, plus `refreshSummary`). `GET /series?hours=24&metric=…`
×10 metrics aggregates ~864,000 rows for one vehicle and is reachable with no credentials
(A-203). Four such requests pin a replica's entire pool; the fifth waits `psycopg_pool`'s 30 s
default then raises `PoolTimeout`, which nothing catches.

**Why it matters:** a single `for i in $(seq 20); do curl '…/series?hours=24…' & done` takes the
API down for every user and loads the single-replica TimescaleDB (500m CPU request) that the
write path also depends on — so read-side abuse stalls ingestion. The failure is an uncounted 500
(A-207), so nothing on a dashboard says why.

**Fix:** (1) `?options=-c%20statement_timeout%3D5000` on the DSN, or `SET LOCAL statement_timeout
= '5s'` in `_fetch`; (2) raise `db_pool_max` to 10 and pass `timeout=5` to `AsyncConnectionPool`;
(3) wrap `_fetch` call sites so `PoolTimeout`/`OperationalError` become a counted 503 with
`Retry-After`, matching ingest's contract; (4) lower `max_window_hours` from 24 to 6, or require
the continuous aggregate above an hour.

**Verify:** `time curl '…/series?hours=24&metric=speed&metric=rpm…'` before/after; run 20 in
parallel and confirm the 21st returns 503 in <5 s instead of a 500 after 30 s.

## MEDIUM

### A-205 — two unbounded-by-fleet-size reading scans per SUMMARY, plus a 20× oversized FLEET window
`services/fleet-api/app/queries.py:185-187, 197-199, 41-47`

See the P-6 verdict for the full evidence.
**Fix:** (a) parameterise `FLEET`'s `INTERVAL '15 minutes'` as `%(stale)s::interval` and pass
`settings.stale_after_seconds` — `SUMMARY` already does exactly this at :187, so the plumbing
exists; a 20× scan reduction for a one-line change with identical output. (b) Memoise the
`SUMMARY` result per `(user_id, whole_fleet)` for `POLL_MS` so N tabs cost one query. (c) Create
the §5.2 `readings_1m` continuous aggregate (absent — A2's slice) and source
`readings_last_minute`/`online` from it. (d) Raise `SERIES_POLL_MS`/`POLL_MS` in `app.js:30-31`
to 10 s/30 s; the 5 s SLO is end-to-end latency, not a required poll rate.

**Verify:** `EXPLAIN (ANALYZE, BUFFERS)` each SUMMARY subquery and the `latest` CTE at
`SIM_COUNT=50` after 20 minutes, comparing rows and `shared read`.

### A-206 — `open(wait=True)` reinstates the startup dependency the comment says it avoids
`services/fleet-api/app/main.py:61`

The comment four lines above says `open=False` was chosen because "constructing a pool that
connects eagerly makes the service's start-up depend on the database being up at that instant,
which under Kubernetes it frequently is not". `wait=True, timeout=60` reinstates exactly that.

**Why it matters:** a TimescaleDB restart or PVC reattach longer than 60 s (likely on FABRIC's
local-path storage) makes lifespan raise, uvicorn exit, and both replicas CrashLoopBackOff with
exponential backoff — so the API stays down well after the database returns. `/readyz`
(:355-363) exists precisely to express "up but not yet able to serve" and is already wired as the
readinessProbe (`fleet-api.yaml:97-102`).

**Fix:** `await _pool.open(wait=False)`; let readiness gate traffic.

**Verify:** `docker compose stop timescaledb`, restart fleet-api, confirm the container stays Up
with `/readyz` → 503 and `/healthz` → 200, then start the DB and watch readiness flip without a
restart.

### A-207 — every 5xx is invisible to metrics and logs
`services/fleet-api/app/main.py:39-41,120-126` + `Dockerfile:21`

`fleet_api_requests_total` is incremented only on success and expected-error paths. `_fetch` has
no exception handling and there is no generic handler or middleware, so **every 5xx is missing
from the metric**, and `--no-access-log` means there is no request log either.

**Why it matters:** the two most likely production failures — `PoolTimeout` (A-204) and the
interval `DataError` (A-208) — both produce a 500 appearing nowhere. A Pipeline Health dashboard
built on this metric shows a flat healthy line while every request fails. §9 names it as an SLO
signal.

**Fix:** replace per-route `.labels().inc()` with one `@app.middleware("http")` labelling `route`
from `request.scope["route"].path` and `status` from `response.status_code`, plus
`@app.exception_handler(Exception)` that logs and returns a counted 500. Drop `--no-access-log`.

**Verify:** stop TimescaleDB, curl, then `curl localhost:8081/metrics | grep
fleet_api_requests_total` and expect a `status="500"` series.

### A-208 — a numeric input laundered through a string into a SQL interval
`services/fleet-api/app/main.py:235-250`

`window_seconds = hours * 3600` is formatted with `f"{window_seconds} seconds"` and cast
`%(window)s::interval`. Python switches to exponent notation below 1e-4, so `?hours=1e-8` produces
`"3.6e-05 seconds"` (verified locally), which Postgres's interval parser rejects.
`hours: float = Query(gt=0)` admits it.

**Why it matters:** an uncaught `psycopg.DataError` → unlogged, uncounted 500 (A-207) from a plain
GET. The deeper defect is the pattern: caller-controlled numerics pass through a *string* into a
SQL type, disconnecting the `gt=0`/`min()` validation from what Postgres will parse.

**Fix:** pass the number and build the interval in SQL —
`AND r.ts > now() - make_interval(secs => %(window_s)s)` and
`time_bucket(make_interval(secs => %(bucket_s)s), r.ts)`. Add a floor:
`hours = min(max(hours, 1/60), settings.max_window_hours)`.

**Verify:** `curl -o /dev/null -w '%{http_code}'
'…/series?hours=0.00000001'` → currently 500, expect 200.

### A-209 — no CSP on either nginx config, and the X-Frame-Options comment reasons backwards
`services/web-ui/nginx.conf:29-36`, `deploy/compose/web-ui-gateway.conf:24-25`

The comment justifying the absent `X-Frame-Options` says "This page *embeds* Grafana rather than
being embedded, so adding DENY here would be cargo cult." But `X-Frame-Options`/`frame-ancestors`
governs whether *this* page may be framed by others; it has no bearing on whether this page frames
something. The conclusion is unsupported and the UI is framable by any origin.

**Why it matters:** with the ack endpoint authenticating a header-less request as admin (A-203), a
framable UI is a clickjacking target for a one-click write. With no CSP, `esc()` is the single and
total XSS mitigation — no defence in depth for the day someone adds a template that forgets it.
CSP is nearly free here because of the no-CDN rule: no external origins, no inline `<script>`.

**Fix:** add to both configs (note `data:` for the inline SVG favicon, and `'unsafe-inline'` for
`style-src` only, which the inline `style="width:…"` attributes at `app.js:224,234` require):
```
add_header Content-Security-Policy "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'" always;
add_header X-Frame-Options "SAMEORIGIN" always;
```
`frame-ancestors 'self'` is the exact header that permits this page to *contain* the Grafana frame
while refusing to *be* a frame — what the comment was reaching for. Also `server_tokens off;`.

**Verify:** `curl -I localhost:8088/` shows both; an `<iframe src="http://localhost:8088/">` on a
`file://` page renders blank; the app including the Grafana frame and gauge bars still renders with
zero CSP violations.

### A-210 — a working default database credential in the settings module
`services/fleet-api/app/settings.py:23`

`db_dsn` has a default containing a literal, non-placeholder password (location only, per
guardrail). The field is the service's database credential and it has a working fallback, so a
deployment that fails to inject `FLEET_DB_DSN` connects with a credential that is in git history
forever instead of failing loudly. The same literal is the stack's de facto default password. Plan
§7.3 is categorical: "Never commit a key, including a 'throwaway local' one."

**Fix:** make it required — `db_dsn: str` with no default, so `pydantic-settings` raises at import.
Both deployment paths already set it. Add `gitleaks` to CI as §7.3 calls for.

**Verify:** `grep -rn 'db_dsn' services/*/app/settings.py` returns no literal containing `@`;
`FLEET_DB_DSN= python -c 'from app.settings import settings'` raises.

### A-211 — no pagination anywhere; the alerts inbox can silently peg at its own cap
`services/fleet-api/app/main.py:288,305,314` + `queries.py:77`

`TRIPS` and `ALERTS` take a `LIMIT` clamped to `max_rows=500` with no `OFFSET`, no cursor and no
total count, so results past the cap are silently dropped; `FLEET` has **no `LIMIT` at all**.

**Why it matters:** `app.js:388` requests `limit=200` and renders `${open.length} open`. At 50
vehicles with four alert kinds the maximum open-alert count is exactly 200, so the inbox can sit
pegged at its cap displaying "200 open" while the real number is higher — in an alerting product,
an operator believing they see every open alert when they do not.

**Fix:** add `OFFSET %(offset)s` with `offset: int = Query(0, ge=0)`, return
`{"items": [...], "limit": n, "offset": n, "truncated": len(rows) == limit}` instead of a bare
array, and have `app.js` show "showing first N" when truncated. Add `LIMIT %(limit)s` to `FLEET`.
**This is an API-contract change under guardrail 6** — `app.js:195-201,387-390` are the only
consumers.

**Verify:** inject 600 alerts, request `limit=200`, confirm `truncated: true`; walk `offset=200`.

### A-212 — alert `detail` is fetched to the browser and discarded; `dtc_events` has no read path
`services/web-ui/public/app.js:349-358` + `services/fleet-api/app/queries.py`

`detail` JSONB is selected by `ALERTS`, `ACK` and `ACK_LOOKUP`, serialised to the browser, then
**never rendered**. Separately `dtc_events` is written by the processor but read by **no statement
and no endpoint**.

**Why it matters:** the DTC code that fired — `P0301`, the thing a mechanic acts on — is the
payload of the `dtc` alert and one of three headline alert families in §5.1/§6.3. It is fetched
all the way to the browser and thrown away, and the dedicated table has no read path, so the
product cannot answer "which codes does this car have". The Grafana panel shows `detail::text`,
making the embedded iframe the *only* place this data is visible — and per A-201 it shows it for
the whole fleet regardless of role.

**Fix:** render `detail` in `alertTable` as an escaped definition list in a new column; add a
`DTCS` statement carrying the same scope predicate behind `GET /api/v1/vehicles/{id}/dtcs`, with a
panel on the detail view.

**Verify:** inject the dtc fault, read `P0301` off the inbox row rather than out of `psql`;
`curl …/vehicles/sim-car-0/dtcs` as another owner returns 404.

## LOW

- **A-213** `app.js:439-456` — `route()` registers its interval *after* an `await`, so rapid
  navigation leaves two `draw` loops writing to one `#view`, and `wireAck` can bind to rows from a
  stale render (an Acknowledge click targets an alert the user is no longer looking at). Fix: a
  generation counter — `const gen = ++state.gen` and guard every `state.timers.push` and `draw()`
  body with `if (gen !== state.gen) return;`.
- **A-214** `app.js:450` — `decodeURIComponent(arg)` throws `URIError` on a malformed escape in an
  `async` route with no `try`, so `#/vehicle/%` yields an unhandled rejection and a permanent
  "Loading…". Fix: a `safeDecode` helper plus `try/catch` calling `renderError`.
- **A-215** `app.js:256` — `esc()` applied to a value `liveness` assigns via `textContent`, so
  entities display literally (`a&amp;b`). Fix: drop the `esc()`; `textContent` is already safe.
- **A-216** `app.js:357` — `data-ack="${a.alert_id}"` is the one server-data interpolation into an
  HTML attribute without `esc()`. Safe today (BIGSERIAL) but the file's own rule has no "the column
  is an integer" exception, and the sibling `class="sev ${esc(a.severity)}"` does escape. Fix:
  `esc()` it; same for the four `${v.status}` interpolations.
- **A-217** `main.py:285-297` — `/vehicles/{id}/trips` returns `200 []` for a nonexistent *and* for
  another owner's vehicle while `/vehicles/{id}` and `/series` both 404. Not a disclosure (the two
  cases are indistinguishable) but an undocumented contract inconsistency. Fix: apply `/series`'s
  confirm-on-empty, and add the three routes to the §8.1 matrix.
- **A-218** `requirements.txt:1-5` — `settings.py` imports `pydantic_settings`, undeclared here; it
  resolves only because `libs/fc_common/pyproject.toml:8` declares a dependency `fc_common` itself
  does not use. Tidying that pyproject breaks four services at image-build time with an
  `ImportError` no unit test catches. Fix: declare it per service.
- **A-219** `requirements.txt:1-5` — direct pins exact, transitives unpinned, no lockfile or hashes.
  `fastapi==0.115.6` admits starlette <0.42 (CVE-2025-54121) and `uvicorn==0.34.0` admits h11 <0.16
  (CVE-2025-43859, request smuggling behind a proxy — and this service *is* behind a proxy).
  Actual exposure low: `python-multipart` is absent so no multipart parser is reachable, and
  `uvicorn[standard]` installs httptools which uvicorn prefers over h11. Hygiene/reproducibility,
  not a live exploit — but "low because of a transitive install detail" is not a property the pin
  expresses. Fix: `pip-compile --generate-hashes` per service plus a `pip-audit` CI step.
- **A-220** `main.py:279` / `app.js:238-243` — `/series` returns `units` the UI never reads; the UI
  hardcodes its own, and the two disagree (`obd.py:30` says `"C"`, the UI renders `"°C"`). Fix:
  consume it or drop it.
- **A-221** `queries.py:73-77` — `ORDER BY length(vehicle_id), vehicle_id` sorts naturally only
  while every ID shares one prefix; add `truck-10` beside `sim-car-9` and it breaks. The
  single-prefix invariant is real (migration 003) but unstated. Fix: state it, or sort on
  `regexp_replace` prefix + numeric ordinal.
- **A-222** `web-ui-gateway.conf:24-25,38` — two drifts from the config it mirrors: it omits
  `Referrer-Policy: same-origin` which `nginx.conf:31` sets, and `location /api/` (trailing slash)
  does not match a request to exactly `/api`, which falls through to `try_files` and serves
  `index.html` — while the cluster's `path: /api` with `pathType: Prefix` *does* route it. The
  file's own header says the ingress is the source of truth when they disagree. Also
  `proxy_pass $fleet_api$request_uri` forwards the **raw** un-normalised URI while nginx matched on
  the normalised one; benign today (FastAPI's router does not resolve `..`, it 404s) but it means
  the gateway is not the component deciding what `/api/...` reaches. Fix: add the header and the
  CSP, change to `location /api`, add `server_tokens off;`.

## ACCEPTED-RISK

### A-223 — ESCALATED: the dev-identity header path
`services/fleet-api/app/settings.py:30-42`, `app/identity.py:62-86`

Documented in §3 Stage 0 and §11 P3. The seam is genuinely well built: `from_headers` is the
single replacement point, `Caller` is the only type routes see, `_looks_like_uuid` keeps a
malformed `sub` from becoming a Postgres cast error, unknown roles are rejected rather than
defaulted, and disabling the flag fails closed to 401 on every route. **Escalating on blast
radius:** the plan's containment — "only tolerable because the cluster is reachable solely through
the SSH bastion tunnel" — does not cover A-203's two vectors (cross-site simple POST from the
operator's own browser; `podSelector: {}` ingress), and the code default being `True` (A-202)
means containment rests on config rather than on the default. The remediating phase (P3) is also
the phase that has not started, so this is the live state, not a transitional one. A-202 and A-203
shrink it to what the plan assumes without waiting for Keycloak — in particular, gating the single
write on the already-present `Caller.verified` field makes the whole dev path read-only for about
two lines.

### A-224 — ESCALATED: anonymous Grafana with Admin role
`deploy/k8s/base/grafana.yaml:58-64`, `docker-compose.yml` grafana env,
`deploy/grafana/provisioning/datasources/timescaledb.yml:8,16-19`

Documented as deliberate (the Stage 0 "no manual steps after `make up`" criterion); the datasource
file itself defers the read-only role to P3 and cites §5.3's "RLS is bypassed by the table owner".
**Escalating:** the documented remediation is insufficient in two ways. (1) It addresses the *role*
but not the *anonymity* — a read-only Grafana role still reads every owner's data, so splitting it
does not restore the §6.6 scope rule; A-201 is the live consequence and is CRITICAL rather than
accepted because the web UI embeds the unscoped dashboard into a per-owner page. (2) `Admin` is
unnecessary for the Stage-0 criterion: anonymous `Viewer` renders provisioned dashboards
identically and cannot edit panels, add datasources or run arbitrary SQL via Explore. That is
strictly cheaper than the plan assumes, available now, and removes "arbitrary DML as the table
owner for anyone who reaches the ingress" from the threat model. `ALLOW_EMBEDDING: true`
additionally strips Grafana's framing protection for *all* origins — needed for the iframe, but it
should be paired with A-209's `frame-ancestors 'self'`.

### A-225 — the hand-rolled scope predicate standing in for RLS
`services/fleet-api/app/queries.py:6-25`

Documented in §5.3 and §6.6; P3 remediates. **Not escalating** — I audited all seven statements
and the implementation holds (see Coverage). Two notes for whoever lands P3: the plan's own warning
that the API role "must not be the table owner, or it bypasses RLS silently" is **already violated
by the DSN**, so the RLS migration must ship *with* a non-owner role or it will appear to work and
enforce nothing; and `SET LOCAL app.user_id/app.role` per §6.6 requires an explicit transaction
block, which `_fetch`'s one-statement-per-`pool.connection()` shape does not provide — each
`_fetch` is its own transaction, so the ACK two-step at `main.py:326-340` spans two.

## Verdict on pre-seeded findings

**P-6 CONFIRMED, and larger than stated in two respects.**

*Claim verified.* `queries.py:197-199` is an exact `count(*)` over a 1-minute slice of the
hypertable. Poll rate confirmed in code, not just the comment: `app.js:30` sets `POLL_MS = 5000`
and `app.js:454-455` calls `refreshSummary()` then `setInterval` on **every** route transition, so
every open tab in every view polls at 5 s (plus one after each ack). At 10 rows/s/vehicle the
60-second window holds 600 rows/vehicle: **30,000 rows at 50 vehicles, 300,000 at 500, 3,000,000 at
5,000** — matching P-6 exactly. At 5,000 vehicles that is 600,000 rows counted per second per open
tab against a write path doing 50,000 rows/s on the single-replica DB — the read side doing twelve
times the work of the write side on the same instance. Neither `readings_pk` nor
`readings_vehicle_ts` helps a time-only predicate (both vehicle-leading), so the plan is the
hypertable's default `ts` index plus a heap fetch per row to get `vehicle_id` for the join — 3M
scattered heap visits against a chunk that is 3–4 GB by mid-day.

*Amplification 1 — two scans, not one.* The `online` subquery immediately above (:185-187) is
`count(DISTINCT r.vehicle_id)` over `now() - 45 seconds`: 75% of the same row volume (2.25M at
5,000 vehicles) plus a sort or hash for the DISTINCT. SUMMARY therefore performs ~5.25M row visits
per poll, not 3M.

*Amplification 2 — `FLEET`'s `latest` CTE is worse, and the fix is nearly free.* `queries.py:41-47`
does `DISTINCT ON (vehicle_id, metric)` over a **15-minute** window: 9,000 rows per vehicle —
**450,000 at 50, 4.5M at 500, 45M at 5,000** — 15× the `readings_last_minute` volume, and it is the
*default view*, so it runs on page load for every user. `DISTINCT ON` needs ordering by
`(vehicle_id, metric, ts DESC)`, which only `readings_pk` provides, and `ts` is that index's
trailing column — so the 15-minute bound cannot seek; it is a filter applied after the scan across
every chunk. The decisive point is that the window is **useless**: `_status()` (`main.py:157-171`)
marks any vehicle whose `last_seen` exceeds `stale_after_seconds = 45` as offline, and the only
other consumer is the `metrics` object the grid renders — so **a reading older than 45 seconds
cannot change the rendered output**. The query scans ~20× more data than it can use, and
`SUMMARY` at :187 already demonstrates the fix. One parameter, 20× less I/O, identical output.

*Fixes in order of cost:* (1) narrow FLEET's window to `%(stale)s::interval` — one line, 20×, no
behaviour change; (2) `statement_timeout` (A-204); (3) memoise SUMMARY per `(user_id,
whole_fleet)` for `POLL_MS`, the direct answer to "per open browser tab"; (4) raise
`POLL_MS`/`SERIES_POLL_MS` — the 5 s figure is the §9 *end-to-end latency* SLO, a statement about
the pipeline, not a required UI poll rate (the comment at `app.js:26-29` conflates them);
(5) create `readings_1m` (absent entirely — A2's slice, and also why `SERIES` has no `res=1m|1h`
path despite §6.6/P3 specifying one) and source both counters from it. An approximate count is
unnecessary if (5) lands; if not, counting a 5-second window and multiplying by 12 scans a twelfth
of the rows for a tile labelled "readings / min" anyway.

## Coverage

Reviewed in full: all four `fleet-api/app/*.py`, its Dockerfile and requirements; web-ui
Dockerfile, `nginx.conf`, `public/app.js` (469), `index.html`, `styles.css`; `web-ui-gateway.conf`.

**Authorization audit — the primary deliverable.** All seven vehicle-touching statements carry the
predicate and placement is correct in each: `FLEET` scopes in the `scoped` CTE and both `latest`
and `open_alerts` join it rather than reading `readings`/`alerts` directly; `SERIES`, `TRIPS`,
`ALERTS`, `ACK_LOOKUP` each join `vehicles` with the predicate in the same WHERE; `SUMMARY`'s five
subqueries all join `scoped`; `READYZ` touches no vehicle data. `ACK` (:150-162) is the one where a
mistake would be catastrophic — an `UPDATE … FROM vehicles v` omitting `v.vehicle_id =
a.vehicle_id` would make the predicate satisfiable by *any* row in `vehicles`, a total bypass; the
join condition is present at :155. Every route reading vehicle data takes `who: Caller =
Depends(caller)` and routes through a predicate-bearing constant. **`whole_fleet` is derived, not
supplied** — `Caller.sees_whole_fleet` computes `role not in SCOPED_ROLES` and `_scope` is the only
producer — though it is derived from an *unverified* role string, which is A-202/A-203 rather than
a predicate defect. The `::uuid` cast is not an injection vector (parameterised, server-bound) and
not an error vector today because `_looks_like_uuid` rejects non-UUIDs first — note for P3 that
this check must be re-applied to the JWT `sub` or every query 500s on a non-UUID subject.
404-vs-403 holds on every path including ACK's two-step: `ACK_LOOKUP` carries the same predicate,
so "no such alert", "not yours" and "yours but invisible" all collapse to one 404 — the fallback
leaks nothing. No string interpolation of any caller-controlled value into SQL anywhere; `bucket`
and `window` are server-derived and bound, `metrics` validated against `fc_common.METRICS`, `limit`
clamped. The "time windows are always bounded" claim at :22-24 is **true but not sufficient** —
bounded is not cheap, which is what P-6 and A-205 are about.

**AuthN against §6.6 — entirely unimplemented, so most AuthN questions have no target.** There is
no JWT code in this service: no JWKS fetch, no RS256 verification, no `iss`/`aud`/`azp`/`exp`
check, no `kid` refresh, no clock skew, and no JWT library in requirements (no pyjwt, python-jose,
authlib). So there is **no algorithm to pin** (alg:none and the HS256-with-public-key downgrade are
unreachable), **no JWKS cache to poison**, and `exp` is unchecked because no token carries one.
`FLEET_ALLOW_DEV_IDENTITY` does not *bypass* JWT validation — it is the only identity mechanism
that exists, and `from_headers` returns `None` unconditionally when false, so the flag is
fail-closed in that direction. It is **not** fail-safe in the other (A-202, A-203).

Could not assess: runtime SQL plans and exact row counts (stack stopped per guardrail 5) — every
figure is derived from the load model and the index definitions, and each finding carries an
`EXPLAIN`/`curl` step for that reason; whether Postgres rejects `'3.6e-05 seconds'::interval`
specifically (the Python half was verified locally; A-208's `make_interval` fix is correct either
way); Grafana's CSRF posture under `ALLOW_EMBEDDING` (Grafana 11 enforces an Origin check on
non-GET, which I could not exercise — hence A-224 is rated clickjacking, not CSRF); browser
behaviour of A-213/A-214 is reasoned, not executed. No static analysis signal at all, and no JS
linter or `npm audit` equivalent — `app.js` has no package manifest by design, so the frontend has
zero automated checking of any kind.

**Test gaps.** `test_fleet_scope.py` covers the identity mapping thoroughly and enforces the
predicate's *presence* structurally (:89-103) — a genuinely good test. What it cannot do is prove
the predicate *works*, and nothing else does: the §8.1 contract pair the plan calls "the regression
test for the entire authorization model" and tells you to write first (`owner` → 404, `admin` →
200) **does not exist**. Add, against TimescaleDB via testcontainers with two owners:
`test_owner_gets_404_for_another_owners_vehicle` and its admin pair, repeated for `/series`,
`/trips`, `/alerts?vehicle_id=`; `test_owner_cannot_ack_another_owners_alert`;
`test_ack_of_an_invisible_alert_is_indistinguishable_from_a_missing_one` (assert identical status
*and* body); `test_ack_predicate_requires_the_vehicles_join` (delete that line from a copy of the
statement and assert an owner can then ack a stranger's alert, so the test documents why it
matters). Unit-level, no containers: `test_no_header_request_is_not_admin` (A-203),
`test_dev_identity_defaults_to_disabled` (A-202), `test_every_route_depends_on_caller` by
introspecting `app.routes` so a new endpoint cannot ship ungated,
`test_statement_list_is_exhaustive` asserting the parametrised list at `test_fleet_scope.py:91`
equals every public uppercase constant in `queries.py` minus `READYZ` (today a new statement can be
added without being tested — the list is hand-maintained),
`test_tiny_hours_does_not_produce_an_exponent_interval` (A-208),
`test_series_window_is_clamped_to_max_window_hours`. For P3: alg-none rejected, HMAC-with-public-key
rejected, expired rejected, wrong `iss`/`aud` rejected, unknown `kid` triggers exactly one JWKS
refetch, and `test_malformed_sub_is_401_not_500` — the regression test for `_looks_like_uuid`
surviving the Keycloak swap.
