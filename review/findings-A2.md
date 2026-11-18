# findings-A2 — stream-processor, SQL, migrations

Reviewer A2. Slice: `services/stream-processor/**`, `db/migrations/*.sql`, `db/migrate.sh`.
All SQL review static — no stack started. `ruff`/`mypy`/`shellcheck`/`pip-audit` absent.

## CRITICAL

### A-101 — no DLQ; a 25-second DB outage permanently destroys telemetry
`services/stream-processor/app/main.py:139-145` + `app/settings.py:23`

Every exception from `handle()` — transient DB error, pool timeout, commit failure, poison
payload alike — takes one path: `msg.nak(delay=5)`. With `max_deliver: 5` that is 1 delivery +
4 redeliveries at 5 s ≈ **20–25 s of total retry budget**, after which JetStream stops
delivering forever. Plan §6.2 specifies `→ DLQ subject TELEMETRY_DLQ after max_deliver`;
**no DLQ exists** — `ingest-api/app/main.py:56-66` declares only `TELEMETRY`, the
`ConsumerConfig` at `main.py:112-118` sets no advisory handling, nothing subscribes to
`$JS.EVENT.ADVISORY.CONSUMER.MAX_DELIVERIES.*`. Only trace is `BATCHES{outcome="error"}`
incrementing 5×, with no distinct "gave up" signal and no record of which data was lost.

**Why it matters:** any TimescaleDB pod restart (image pull, OOM at the 4Gi limit, node drain,
PVC remount) exceeds 25 s, so plan §8.2's own chaos test ("kill timescaledb → processor nacks,
JetStream retains, backfills on return") loses data instead of passing, violating the §9 SLO
"zero data loss across any single-pod restart". Same path fires on cold start before the
migrate Job finishes: `readings` does not exist, every batch errors, 25 s later the first
telemetry of the deployment is gone.

**Fix:** (1) classify errors — `psycopg.errors.OperationalError`/`PoolTimeout`/`InterfaceError`
are infra: do not burn a delivery; `nak(delay=min(60, 2**attempt))` with `max_deliver` ≥ 1000,
or stop fetching and retry in-process until the pool recovers. (2) `DataError`/
`ValidationError`/FK violations are poison: publish raw payload to `TELEMETRY_DLQ` and
`msg.term()` immediately. (3) declare `TELEMETRY_DLQ` and add `processor_dlq_total`.

**Verify:** `tests/unit/test_processor_ack.py::test_infra_error_does_not_consume_delivery_budget`
with a pool stub raising `OperationalError`; integration: pause the DB container 60 s under
load, assert `count(*)` over the window equals `sim_readings_sent_total`.

## HIGH

### A-102 — advisory lock leaks on any statement error, silently stopping all rollups
`services/stream-processor/app/rollup.py:140,144-148`

`pg_try_advisory_lock` is **session**-scoped. `pool.connection()` wraps the body in one
transaction, so if any of the four `STATEMENTS` raises, the transaction enters `INERROR` and the
`finally` at :148 runs `pg_advisory_unlock` against an aborted transaction →
`InFailedSqlTransaction`, which also **masks the original error** in the log at :159. Rollback
does not release session-level advisory locks, and `psycopg_pool`'s putconn rolls back without
`DISCARD ALL`.

**Why it matters:** the next pass takes a different pooled connection, the lock fails, and every
replica logs `PASSES{outcome="skipped"}` — which is *also* the normal healthy value for 5 of 6
replicas, so the stall is unobservable. Trips, sustained overheat, weak-charging and auto-close
all stop. Recovery only at `max_lifetime` (default 3600 s) — up to an hour of no rollups per
single error, or never if the pool keeps returning the same connection (advisory locks are
re-entrant, so that replica keeps working while permanently locking out the other five).

**Fix:** one line — `SELECT pg_try_advisory_xact_lock(%s)` and delete the `try/finally` at
:144-148. Transaction-scoped locks release on commit *and* rollback.

**Verify:** `test_rollup_sql.py::test_advisory_lock_released_after_statement_error` — append
`("boom", "SELECT 1/0")` to `STATEMENTS`, call `run_once` twice, assert the second returns
`True` and `SELECT count(*) FROM pg_locks WHERE locktype='advisory'` is 0.

### A-103 — `alerts_one_open` omits severity, so critical alerts are silently discarded
`db/migrations/001_init.sql:74-75` vs `app/alerts.py:20-21` and `rollup.py:35`

Index keys on `(vehicle_id, kind)` with no `severity`, so the two distinct alerts plan §6.3
defines per kind collapse into one and which survives is a race. On a rising coolant ramp the
sustained `overheat`/**warn** (>110 °C for 30 s) opens first, after which the single-sample
`overheat`/**critical** (>120 °C) hits `ON CONFLICT DO NOTHING` and is **silently discarded** —
the critical overheat alert the product exists for can never fire for a slow thermostat failure.
Same collapse for `weak_battery`. With the sim's injected overheat fault the race inverts (0.03/s
curve crosses 110 at t≈16 s, 120 at t≈33 s, before the 30 s sustain completes at t≈46 s), so the
demo loses the *warn* instead. Compounding: `main.py:93-94` increments
`processor_alerts_opened_total` for every *attempt* including suppressed ones.

**Fix:** preferred — keep one row per kind and escalate in place:
`DO UPDATE SET severity='critical', detail=EXCLUDED.detail WHERE alerts.severity='warn'`.
Alternative: add `severity` to the index in a `004` migration and match both `ON CONFLICT`
clauses. Separately count real inserts via `RETURNING alert_id` + `cur.rowcount`.

**Verify:** `test_rollup_sql.py::test_critical_overheat_escalates_an_open_warn` — seed 40 s at
112 °C, `run_once`, insert a 125 °C sample via `handle()`, assert exactly one open overheat row
with `severity='critical'`.

### A-104 — the sliding TRIPS window manufactures spurious trips (~40,000 bogus rows/day at 50 cars)
`services/stream-processor/app/rollup.py:85,89-92,101-103`

`lag(ts) IS NULL` treats the *window edge* as a session start. For a real trip `[t0, t1]`, once
`now() - 6 hours` passes `t0` the `running` CTE no longer sees the trip's true first sample, so
`min(ts)` becomes "first rpm>400 sample after the window edge" — advancing 60 s every pass.
`ON CONFLICT (vehicle_id, started_at)` therefore never matches and each pass inserts a **new**
truncated trip. Each real trip of duration *D* spawns ≈ `(D-60)/60` phantom rows — ~19 for a
20-minute trip. The sim parks every ~15–40 min, so at 50 cars driving ~60% of the time this is
on the order of 40,000 bogus rows/day, and `fleet-api/app/queries.py:194-196`'s
`distance_today_km` sums `trips.distance_km` — so the headline fleet KPI multi-counts every trip.
The per-vehicle trip list shows the same trip ~20 times with shrinking distances.

**Fix:** (a) make the session start a property of the data: replace the `lag(ts) IS NULL` branch
with a `NOT EXISTS` probe for any rpm>400 sample in the preceding 180 s, so a truncated session
is simply not a start. (b) Add a watermark — `CREATE TABLE rollup_state (name TEXT PRIMARY KEY,
watermark TIMESTAMPTZ NOT NULL)` in `004`, scan only `ts > watermark - INTERVAL '10 minutes'`,
advance to `max(ended_at)` of completed sessions. This also fixes A-105.

**Verify:** `test_rollup_sql.py::test_window_edge_does_not_manufacture_partial_trips` — seed a
20-minute trip starting 6 h 10 min ago, `run_once` five times with the clock advanced 60 s each,
assert `count(*) from trips == 1`.

### A-105 — TRIPS cannot complete in its 60 s interval past ~200 vehicles (P-5, understated)
`services/stream-processor/app/rollup.py:85,112-116`

`running` filters `metric='rpm' AND value>400 AND ts > now() - INTERVAL '6 hours'` with no
`vehicle_id`. **No index supports a metric-leading predicate** — `readings_pk` and
`readings_vehicle_ts` are both `vehicle_id`-leading — so the access path is Timescale's default
`(ts DESC)` index or a chunk seq scan. With chunk exclusion at **1-day** granularity (A-111) the
6-hour window reads one to two whole day chunks: **43.2 M rows at 50 cars (~3 GB), 86 M if the
window straddles midnight** — per pass, every 60 s, against a container requesting 1Gi. Then
`measured` joins `readings` on `(vehicle_id, ts BETWEEN ...)` with **no metric filter**, pulling
all 10 metrics while aggregating only `speed` and `coolant_temp` — 80% of joined rows discarded.
At 200–300 vehicles this is 12–24 GB of I/O per pass; passes serialise behind `await run_once`
(:155) so the effective period becomes *duration + 60 s* and trips/alerts go stale with no error.

**Fix:** watermark (A-104) is primary; add `AND s.metric IN ('speed','coolant_temp')` at :115;
add `CREATE INDEX readings_metric_ts ON readings (metric, ts DESC) INCLUDE (vehicle_id, value)`;
`SET LOCAL statement_timeout = '30s'` per pass so an overrun fails loudly.

**Verify:** `EXPLAIN (ANALYZE, BUFFERS)` TRIPS at 50 seeded vehicles × 6 h; assert no
`Seq Scan on _hyper_*_chunk` and `shared read` < 100 MB. Add `processor_rollup_duration_seconds`
and alert at > 30 s.

### A-106 — compression and retention policies are entirely absent (P-8)
`db/migrations/` — no file

`git grep` finds `add_compression_policy`, `add_retention_policy`, `timescaledb.continuous`,
`compress_segmentby`, `readings_1m`, `readings_1h` **only** in `docs/TECHNICAL_PLAN.md:240-253`.
`db/migrations/` contains `001`, `002`, `003` and no policy DDL. §6.4's own arithmetic
(500 rows/s × 86,400 × ~70 B ≈ 3–4 GB/day against a 20Gi PVC) gives ~5 days to a wedged
database, and §15 says 50-car runs have already happened — live exposure, not a projection.
Second-order: §5.2's rationale for narrow rows ("compress far better with
`segmentby = vehicle_id, metric`") is unrealised, and with no `readings_1m`/`readings_1h` the
API's `res=1m|1h` contract is served by `time_bucket` over **raw** rows
(`fleet-api/app/queries.py:87-101`) — a 24 h chart scans 864,000 rows/metric/vehicle.

Graded HIGH rather than accepted-risk: the DDL is already written in §5.2, §12 schedules it for
P4 (the next phase), and §15 shows the load tests that fill the PVC have already run.

**Fix:** `004_retention.sql` with §5.2's `ALTER TABLE readings SET (timescaledb.compress, ...)`,
`add_compression_policy('readings', INTERVAL '24 hours')`,
`add_retention_policy('readings', INTERVAL '7 days')`, both continuous aggregates and their
policies, plus — missed by §5.2 — retention for `alerts`/`dtc_events` (neither is a hypertable,
so both need an explicit DELETE job or conversion; see A-108). Keep compress-after (24 h) above
the sim's 30-minute buffer so backfill never decompresses a chunk.

**Verify:** `test_migrations.py::test_policies_exist` — apply all migrations to a fresh
`timescale/timescaledb:2.17.2-pg16` and assert `timescaledb_information.jobs` contains
`policy_compression` and `policy_retention`; assert PVC growth flattens over a 2-hour 50-car run.

### A-107 — `weak_battery` never auto-closes; a parked healthy car pins it open forever
`services/stream-processor/app/rollup.py:70`

`WEAK_CHARGING` opens only when `module_voltage < 13.0` **AND** a same-timestamp `rpm > 500` — an
engine-running charging fault. `CLOSE_STALE` closes only when no `module_voltage < 13.0` exists
in 5 minutes, with the rpm qualifier **dropped**. A healthy resting battery is 12.6 V
(`fc_common/obd.py:48`) and the sim reports 12.6 ± 0.15 whenever parked
(`vehicle-sim/app/model.py:157`) — which is `< 13.0`. So `NOT EXISTS` always finds a match and
the alert never closes. With `alerts_one_open`, that vehicle can never raise another
`weak_battery` alert for the life of the database.

**Fix:** mirror the open condition at :70 — add
`AND EXISTS (SELECT 1 FROM readings e WHERE e.vehicle_id=r.vehicle_id AND e.ts=r.ts AND
e.metric='rpm' AND e.value>500)`, factored with A-109's tolerance join.

**Verify:** `test_rollup_sql.py::test_weak_battery_closes_once_the_engine_stops` — seed 2 min of
12.0 V @ 1800 rpm, `run_once`, then 6 min of 12.6 V @ 0 rpm, `run_once`, assert
`closed_at IS NOT NULL`.

### A-108 — `dtc_events` upsert can never conflict; ~2.1 M rows/day at 50 cars
`services/stream-processor/app/main.py:48-53,86-89` + `db/migrations/001_init.sql:87`

Conflict target is PK `(vehicle_id, code, first_seen)` and `first_seen` is bound to `latest_ts` —
the newest timestamp **in the current batch**. Every batch has a different `latest_ts`, so the
`DO UPDATE` is dead code except on exact redelivery. The sim reports stored codes on every batch
*by design* (`vehicle-sim/app/model.py:190-197`, whose docstring asserts the upsert is
idempotent), so a single P0301 produces a new row every 2 s — 30 rows/min/vehicle, ~2.1 M
rows/day at 50 cars — each with `first_seen == last_seen`, destroying the column's meaning.
`dtc_events` is a plain table, not a hypertable, so A-106's retention cannot apply to it.
Aggravating: nothing reads `dtc_events` — `git grep` finds only the DDL, this upsert and 003's
guard. It is a write-only unbounded table.

**Fix:** key on the open episode. In `004`:
`CREATE UNIQUE INDEX dtc_events_open ON dtc_events (vehicle_id, code) WHERE cleared_at IS NULL;`
then `ON CONFLICT (vehicle_id, code) WHERE cleared_at IS NULL DO UPDATE SET last_seen =
GREATEST(dtc_events.last_seen, EXCLUDED.last_seen)`. Add a `CLEAR_STALE_DTC` statement setting
`cleared_at` when no `mil_on >= 1` reading exists in 5 minutes. Then either surface the table
through the Fleet API or delete it.

**Verify:** `test_rollup_sql.py::test_dtc_event_is_one_row_per_episode` — `handle()` three times
with the same code and ascending timestamps, assert one row with `first_seen` = first,
`last_seen` = third.

## MEDIUM

### A-109 — `WEAK_CHARGING`'s exact-timestamp self-join breaks on real hardware; wrong severity
`services/stream-processor/app/rollup.py:44`

`e.ts = r.ts` is sound only because `vehicle-sim/app/main.py:156-160` computes one
`datetime.now()` per tick and stamps all ten metrics with it. A real ELM327/socketCAN reader —
which plan §5.1 says keeping to genuine PIDs makes "a swap of the reader, not a rewrite" — polls
PIDs sequentially at ~50–100 ms each, so rpm and module_voltage would never share a
microsecond-precision `TIMESTAMPTZ` and the charging-fault alert would **silently stop existing**.
Two spec mismatches in the same statement: §6.3 defines `module_voltage < 13.0 with rpm > 500` as
**critical** but :50 opens `'warn'`; and the §6.3 resting-voltage warn rule (`< 12.2 V with
rpm = 0`) is implemented nowhere — `BATTERY_WEAK_RESTING_V` is used only at `alerts.py:29` as
`-1.0`, an 11.2 V floor the sim's own weak_battery fault never reaches (it reports 11.4 V).

**Fix:** replace the equality join with a tolerance `JOIN LATERAL` taking the most recent rpm
within 2 s (served by `readings_pk`); change `'warn'` to `'critical'` at :50; add the resting
rule as a fifth statement.

**Verify:** `test_rollup_sql.py::test_weak_charging_tolerates_per_metric_timestamp_skew` — seed
module_voltage and rpm 120 ms apart, assert the alert still opens.

### A-110 — the whole rollup pass runs in one transaction
`services/stream-processor/app/rollup.py:138-148`

Three problems in one. (1) `pool.connection()` commits only at scope exit, so alerts found by
the first statement are invisible to the API until the multi-minute TRIPS statement finishes —
alert latency equals pass duration, against a 5 s §9 SLO. (2) A failure in TRIPS rolls back the
three alert statements that already succeeded. (3) The transaction holds a snapshot for its whole
duration, blocking autovacuum's horizon on `readings` — the highest-churn table — producing the
bloat A-106's missing compression cannot absorb.

**Fix:** one transaction per statement; hold the lock via A-102's xact-lock pattern or set
`conn.autocommit = True`. Add `SET LOCAL statement_timeout='30s'` and `lock_timeout='5s'`, and a
`processor_rollup_statement_seconds{name}` histogram — the `name` loop variable at :145 is
currently unused.

**Verify:** `test_rollup_sql.py::test_a_failing_statement_does_not_roll_back_earlier_ones`;
confirm `pg_stat_activity.xact_start` age stays under 30 s during a 50-car run.

### A-111 — `chunk_time_interval` is 1 day against the file's own advice (P-9)
`db/migrations/001_init.sql:34-36`

Contradicts the comment two lines above (:32-33, "Drop to 1-4 hours past ~10 cars") and §6.4.
The project targets 50 cars and §15 reports 50-car runs done, so the shipped value is wrong for
the shipped scale. Beyond the RAM working-set argument, chunk exclusion is the only partition
pruning Timescale has — the day-granularity chunk is what turns A-105's 6-hour window into a
43 M-row read, and it blunts compression granularity (a chunk compresses only once closed, so
compress-after-24h on 1-day chunks lags ~2 days).

**Fix:** `SELECT set_chunk_time_interval('readings', INTERVAL '2 hours');` in `004` — affects new
chunks only, safe with live data. Amend 001's comment to point at 004.

**Verify:** `test_migrations.py::test_chunk_interval_is_sized_for_the_target_fleet` asserting
`timescaledb_information.dimensions.time_interval` ≤ 4 hours.

### A-112 — `ack_wait` measured against a serial 100-message loop with no keepalive
`services/stream-processor/app/settings.py:21` + `app/main.py:134-138`

`ack_wait_seconds: 30` against a serial loop over up to `fetch_batch: 100`, with no
`msg.in_progress()`. Each `handle()` costs ≥1 round trip for the readings `executemany`, plus one
**additional sequential** round trip per DTC code (:86-89) and per single-sample alert (:90-91) —
and with `mil_on` set, `alerts.evaluate` returns a hit for *every* 1 Hz sample, so a 10 s batch
issues ~10 extra round trips. If the loop exceeds 30 s (≈300 ms/message) the earliest messages'
ack_wait expires and JetStream redelivers them **while this replica is still processing them** —
duplicate work, duplicate alert attempts, and one of the 5 `max_deliver` deliveries burned per
occurrence, feeding A-101.

**Fix:** `await msg.in_progress()` every N messages; collapse the two per-row loops into
`executemany(UPSERT_DTC, ...)` and `executemany(OPEN_ALERT, opened)`; size `fetch_batch` so
`fetch_batch × p99(handle) < ack_wait/2`.

**Verify:** `test_processor_ack.py::test_in_progress_is_sent_for_long_batches`; integration:
`nats consumer info processor` shows zero `num_redelivered` in a steady 50-car run.

### A-113 — FK violation treated as retryable; one unseeded vehicle black-holes its data
`db/migrations/001_init.sql:27` + `app/main.py:139-145`

`readings.vehicle_id REFERENCES vehicles` means a batch from a vehicle with no `vehicles` row
fails `ForeignKeyViolation` → nak → 5 deliveries → gone (A-101). Reachable today: `002` seeded
`sim-car-01..50` and `003:41-46` **deletes** `sim-car-50`, while the StatefulSet derives identity
from the pod name with no cap (`max_vehicles: 50` guards only the Compose ordinal-claim path).
Scaling to 51 replicas produces a pod whose every batch is accepted 202 by ingest (which never
consults `vehicles`) then silently destroyed. Secondary: the FK takes `SELECT ... FOR KEY SHARE`
on the parent tuple for **every inserted reading** — 10/s/vehicle on the same 50 tuples —
inflating multixact IDs and WAL on the hottest write path.

**Fix:** treat `ForeignKeyViolation`/`DataError` as poison in A-101's classifier (DLQ + `term()`,
log `vehicle_id`); add `processor_unknown_vehicle_total{vehicle_id}`; have ingest reject unknown
vehicles with 403 when it gains the revocation denylist (§16 item 6 — same cached `vehicles`
read). Keep the FK but note the multixact cost in the write-up.

**Verify:** `test_processor_ack.py::test_unknown_vehicle_is_terminated_not_retried`.

### A-114 — nothing bounds device-supplied `ts`; one skewed clock permanently breaks alerting
`services/stream-processor/app/main.py:64` + `libs/fc_common/fc_common/models.py:32-37`

`Reading._tz_aware` only attaches UTC to naive timestamps; neither ingest nor the processor
compares `ts` to `now()`. A device a year fast writes rows into far-future chunks no retention
policy will drop, and **every** `ts > now() - INTERVAL 'N'` window in `rollup.py` (:32, :46, :67,
:85) matches a future row forever. A single future `coolant_temp = 130` makes `CLOSE_STALE`'s
`NOT EXISTS` false for all time, so that vehicle's overheat alert can never auto-close — and
`alerts_one_open` then blocks every real overheat alert for it. One misconfigured clock is a
permanent, un-clearable denial of alerting for that vehicle.

**Fix:** add a `Reading` validator rejecting `ts > now() + 60s` or `ts < now() - 48h` (bounded by
the sim's 30-min buffer plus slack) so it fails at the edge where the 400 contract exists;
re-assert in `handle()` as a `term()`-worthy poison condition. A `CHECK` constraint is not
expressible on a hypertable with a mutable function, so enforce in the application.

**Verify:** `test_models.py::test_future_timestamp_rejected`;
`test_rollup_sql.py::test_future_reading_cannot_pin_an_alert_open`.

### A-115 — backfilled alerts are auto-closed before anyone sees them
`services/stream-processor/app/rollup.py:61,67` + `app/main.py:74,79`

Single-sample alerts open with `opened_at = reading.ts` — the *device's* timestamp. After a
store-and-forward replay (up to 30 min), a critical overheat from 20 minutes ago is inserted and
the very next `CLOSE_STALE` pass (≤60 s later) finds no qualifying reading within
`now() - INTERVAL '5 minutes'` and closes it. The alert never appears in the inbox
(`queries.py:135` `only_open` filter). This silently undoes the feature the plan is proudest of
demonstrating (§6.5, §14: "kill NATS for two minutes, watch the gap fill in") — the gap fills in,
and the alerts it contained vanish.

**Fix:** add `AND a.opened_at < now() - INTERVAL '5 minutes'` as a guard so a freshly-inserted
historical alert survives at least one operator poll; set `closed_at` to the last qualifying
reading's `ts` rather than `now()`; surface closed-but-unacked alerts in the inbox.

**Verify:** `test_rollup_sql.py::test_backfilled_alert_is_not_immediately_closed`.

### A-116 — three defects from hardcoding 1 Hz and a comment that does not match the code
`services/stream-processor/app/rollup.py:34,55,107-109,77-78`

(a) `SUSTAINED_OVERHEAT`'s `HAVING max(ts) - min(ts) >= INTERVAL '30 seconds'` measures the
**span** between first and last >110 °C sample, not a sustained condition: two one-second spikes
100 s apart satisfy it, so a car that touched 111 °C twice while cooling raises a false overheat.
Its sibling `WEAK_CHARGING` uses `count(*) >= 10` — the two rules apply inconsistent criteria.
(b) `distance_km = sum(speed)/3600.0` is a **rectangular** (left-Riemann) sum, not the
"trapezoidally" the comment at :77-78 claims, and `3600.0` silently encodes
`SIM_SAMPLE_HZ = 1.0`; `settings.py:25` makes the rate configurable, so doubling it doubles every
reported distance with no error anywhere.

**Fix:** (a) `HAVING count(*) >= 30 AND max(ts) - min(ts) >= INTERVAL '30 seconds'`, or properly
island the >110 run. (b) derive the divisor from the data (elapsed seconds ÷ speed-sample count),
and fix the comment to say "rectangular".

**Verify:** `test_rollup_sql.py::test_sustained_overheat_rejects_two_isolated_spikes` and
`::test_distance_is_independent_of_sample_rate`.

### A-117 — `ended_at` is never NULL; the 180 s split is off by one
`services/stream-processor/app/rollup.py:89-91,101,118-125`

`bounds` sets `ended_at = max(ts)` unconditionally and the `DO UPDATE` rewrites it each pass, so
the current drive is reported as a completed trip that keeps growing — `001_init.sql:52` declares
`ended_at` nullable precisely to express "still driving", and nothing uses it. Separately
`ts - lag(ts) > INTERVAL '180 seconds'` is strictly greater, so a gap of exactly 180.000 s
**merges** two trips where §6.3 specifies "separated by ≥180 s".

**Fix:** `>` → `>=` at :90; leave `ended_at` NULL while `max(ts) > now() - INTERVAL '180 seconds'`
and fill it on the pass after the gap is confirmed.

**Verify:** `::test_gap_of_exactly_180s_splits_the_trip` and `::test_in_progress_trip_has_null_ended_at`.

### A-118 — the `overrev` alert is auto-closed but never opened
`services/stream-processor/app/rollup.py:63,71` + `app/alerts.py`

`CLOSE_STALE` handles `kind IN ('overheat','weak_battery','overrev')` with a full `rpm > 6000`
predicate, but **no statement inserts an `overrev` alert**: `alerts.evaluate` has no rpm branch,
`STATEMENTS` has no overrev rule, and `RPM_OVERREV = 6000.0` is dead (`git grep` finds only its
definition). §6.3 defines overrev warn as "rpm > 6000 sustained 5 s", and §11's P4 exit criterion
is "**every** alert kind fires on an injected fault and acks" — unmeetable as written. There is
no `FAULT=overrev` in the sim either.

**Fix:** add a fifth statement mirroring `SUSTAINED_OVERHEAT` (`metric='rpm' AND value>6000`,
`HAVING count(*) >= 5`, 2-minute window) using `RPM_OVERREV`, plus the matching sim fault. Or
delete overrev from `CLOSE_STALE:63,71` and from §6.3 so the gap is not mistaken for a working
rule.

**Verify:** `::test_overrev_opens_after_five_seconds_above_6000`.

### A-119 — `dtc` alerts open every sample and never close, blinding the vehicle to later codes
`services/stream-processor/app/alerts.py:23-24,35-38` + `rollup.py:63`

`from_dtcs` returns an alert whenever `codes` is non-empty (not "any **new** code" as §6.3
specifies), and the sim reports stored codes on every batch, so `OPEN_ALERT` runs once per batch
forever. `evaluate` additionally returns a `dtc` alert for *every* `mil_on >= 1` reading — 1 Hz
per vehicle. `CLOSE_STALE:63` omits `'dtc'`, so the first one stays open permanently and
`alerts_one_open` discards every subsequent one — a vehicle that once threw P0301 can never
alert on P0171. Each suppressed `ON CONFLICT DO NOTHING` still performs a speculative insertion:
a dead tuple and a consumed `BIGSERIAL` per attempt, ~1/s/vehicle, with no retention to reclaim
it (A-106).

**Fix:** detect transitions in SQL — open a `dtc` alert only when
`NOT EXISTS (... dtc_events WHERE vehicle_id=... AND code=... AND cleared_at IS NULL)` using
A-108's episode index; move the `mil_on` rule into `rollup.STATEMENTS` keyed off
`CLEAR_STALE_DTC`; add `'dtc'` to `CLOSE_STALE:63` with a 5-minute `mil_on >= 1` absence
predicate.

**Verify:** `::test_dtc_alert_closes_when_the_mil_goes_out` and
`::test_a_second_distinct_code_opens_its_own_alert`.

### A-120 — `asyncio.gather` leaves one task orphaned while the pool closes underneath it
`services/stream-processor/app/main.py:177-183,145,149`

No `return_exceptions` and no `TaskGroup`. If `consume()` raises — NATS unreachable at startup,
or an unprotected `msg.nak()` at :145 failing during a reconnect, which escapes its `except` and
unwinds the `while` loop — `gather` re-raises **without cancelling** `rollup.run`, and the
`finally` at :182-183 then calls `pool.close()` while the rollup task is mid-statement. Reverse
order is equally bad: `nc.drain()` at :149 is skipped on every exceptional path, abandoning
in-flight acks. The process dies and Kubernetes restarts it, but the logs are "pool closed" /
"task destroyed but pending" noise masking the real cause while A-101's retry budget burns.

**Fix:** `async with asyncio.TaskGroup() as tg:` (3.12 is the target per the Dockerfile) so a
failure cancels the sibling deterministically before the `finally`; wrap `msg.nak()` in its own
`try/except`; move `nc.drain()` into a `finally`.

**Verify:** `test_processor_lifecycle.py::test_consumer_failure_cancels_the_rollup_loop`.

## LOW

### A-121 — every replica runs the rollup loop (P-7); cost small, observability is the real issue
`services/stream-processor/app/main.py:178-181`

Confirmed: no replica-role gate. But a losing replica costs one pooled round trip per 60 s
(`pg_try_advisory_lock` → False, connection released at scope exit), so `db_pool_max: 4` is never
pressured — 5 wasted round trips/minute is noise. The real defects the pattern enables are A-102
(any replica can leak the global lock and stall the others) and the observability gap:
`PASSES{outcome="skipped"}` is *both* the healthy steady state for 5 of 6 replicas and the
symptom of a permanent stall.

**Fix:** keep the loop (it preserves statelessness and avoids leader election) but add
`processor_rollup_last_success_seconds` as a Gauge set after a successful pass, and alert when
`time() - max(gauge) > 180`. Optionally gate on `PROCESSOR_ROLLUP_ENABLED` so a single-replica
CronJob can own it later — the §6.3 `pg_cron` alternative.

### A-122 — the processor does not re-assert the 500-reading cap
`services/stream-processor/app/main.py:62-66` + `libs/fc_common/fc_common/models.py:17,72`

`TelemetryBatch.readings` deliberately has no `max_length`, so `handle()` materialises whatever
arrives. Today bounded at 500 by ingest (≈4 MB per 100-message fetch, comfortable inside the
384Mi limit) so unbounded memory is **not** live. But the bound is enforced one service away over
a NATS connection with no publish authorisation — the NetworkPolicy restricts *who can connect*,
not *what they may publish* — so anything reaching NATS can post a 500 MB `TELEMETRY.*` message
and OOM-kill every replica in a loop.

**Fix:** two lines in `handle()` — reject over `MAX_READINGS_PER_BATCH` via A-101's `term()` path
— plus `max_bytes` sizing on the stream.

**Verify:** `test_processor_ack.py::test_oversized_batch_is_terminated_not_retried`.

### A-123 — migration filenames interpolated unquoted into SQL literals; no checksum
`db/migrate.sh:29,39`

`"... WHERE filename = '$name'"` and `"... VALUES ('$name')"`. `$name` is repo-controlled today
so it is safe, but a filename containing a single quote breaks the run, and the pattern becomes
an injection the moment any part of the path is not. Separately, migrations are tracked by
**filename only, with no checksum**, so editing an applied migration in place is silently ignored
on every existing database — 003's header shows the author already reasoning around this.

**Fix:** `psql -v name="$name" -c "... VALUES (:'name')"` using psql's quoted interpolation. Add a
`sha256 TEXT` column plus a mismatch check.

**Verify:** `test_migrations.py::test_rerun_is_a_noop_and_detects_edited_migrations`.

### A-124 — two metrics do not mean what their names and §9 say
`services/stream-processor/app/main.py:33-38,133,152-158`

`BATCH_SECONDS` (`processor_batch_duration_seconds`) wraps the loop over an entire **fetch** of
up to 100 messages, not one telemetry batch, so the §9 SLO panel reads ~100× high and is
insensitive to per-batch regressions. `PENDING` (`processor_consumer_pending`) is set by every
replica to the same consumer-wide `num_pending`, so any Grafana `sum()` reports 6× the real lag
at full KEDA scale — and lag is the number §15 says the scaling evidence rests on.
`_publish_lag`'s bare `except Exception: pass` also silently freezes the gauge at its last value
if `consumer_info()` starts failing, which looks identical to "lag is stable".

**Fix:** move `BATCH_SECONDS.time()` inside the `for msg in msgs` loop and add a separate
`processor_fetch_duration_seconds`; use `max()` not `sum()` in the dashboard, or read lag from
NATS monitoring (one source of truth, as KEDA does); increment
`processor_lag_poll_errors_total` instead of swallowing.

### A-125 — Dockerfile layer order defeats the dependency cache
`services/stream-processor/Dockerfile:7-11`

`COPY libs/fc_common` + install precedes `COPY requirements.txt` + install, so editing any shared
model invalidates the expensive `psycopg[binary]` layer on every build. `pip install` also runs
as root before `USER app`, and no hashes are pinned. Correct here: `python:3.12-slim` matching CI,
non-root UID 10001, `PYTHONDONTWRITEBYTECODE`, no `hostPort`.

**Fix:** swap the two COPY/install pairs; add `--require-hashes` with a compiled lock file.
*Flagged for A4's cross-cutting Dockerfile pass; owning service is stream-processor.*

### A-126 — 003's guarded DELETE leaves phantom vehicles forever
`db/migrations/003_vehicle_ids_ordinal.sql:41-46`

Any of `sim-car-01..09`/`sim-car-50` with readings, trips, alerts or DTC history survives the
cleanup (correctly — the `ON DELETE CASCADE` would take the history with it), so a database that
ran under 002's padded scheme permanently shows up to 10 duplicate vehicles in the fleet grid,
each with stale metrics, sorted adjacent to their unpadded twins by `queries.py:77`. This is the
only destructive statement in the migration set and it is correctly guarded; all three migrations
are otherwise idempotent and re-runnable.

**Fix:** add `retired_at TIMESTAMPTZ` to `vehicles` in `004`, set it on the orphans instead of
deleting, and filter `retired_at IS NULL` in the `scoped` CTE.

## ACCEPTED-RISK

### A-127 — ESCALATE to MEDIUM: processor connects as the table owner
`deploy/k8s/base/processor.yaml:55-56` + `app/settings.py:25`

Plan §5.3 documents the hazard ("The API's DB role must not be the table owner, or it bypasses
RLS silently") and the Grafana datasource schedules a split for P3. **Escalating:** the plan only
ever commits to splitting *Grafana's* and *the API's* roles; nothing schedules a least-privilege
role for the **processor** — the component reachable (indirectly) from untrusted device input,
which needs only `SELECT` on `vehicles` plus `INSERT`/`UPDATE` on four tables yet currently holds
`DROP`/`TRUNCATE`/`ALTER ... DISABLE ROW LEVEL SECURITY` on all of them, with the *same
credential* as `pg-backup` and `migrate`. Cheaper fix the plan does not consider: six lines in
`004` creating a `fleet_writer` role plus a second secret key — strictly less work than the RLS
migration it is currently bundled behind.

**Verify:** `has_table_privilege('fleet_writer','readings','TRUNCATE')` is false and a 50-car run
still writes.

### A-128 — ESCALATE: the single-replica data tier's accepted risk does not hold as written
`deploy/k8s/base/nats.yaml:5`, `timescaledb.yaml` vs `app/settings.py:23`

Accepted by §10 with remediation = `pg-backup` CronJob + a rehearsed restore in P8.
**Escalating:** the accepted risk as written is *availability*. A-101 silently converts it into a
*data-loss* risk at a vastly lower threshold — a **25-second** pod reschedule or OOM kill, not a
node loss, destroys in-flight telemetry with no DLQ and no record. JetStream's replay, which is
the entire stated justification for accepting the SPOF, is bypassed because the consumer gives up
before the database returns. `pg-backup` cannot restore data discarded before it ever reached the
database. Fixing A-101 is what makes this accepted risk actually hold.

### A-129 — narrow rows are the right call, but currently pay their cost and collect no benefit
`db/migrations/001_init.sql:25-30`

A deliberate §5.2 decision and the right one; `queries.py:62-66`'s `jsonb_object_agg` shows the
payoff. Noting the dependency rather than escalating: §5.2's stated justification is explicitly
that narrow rows "compress far better with `segmentby = vehicle_id, metric`" — and compression
does not exist (A-106). Until `004` lands, narrow rows pay ~70 B for an 8-byte measurement and
collect none of the benefit, which is roughly half of the 5-day PVC exhaustion.

### A-130 — `vehicles_revoked` indexes a denylist no code reads
`db/migrations/001_init.sql:20-22`

`ingest-api/app/main.py` holds no database connection; §16 item 6 names this as "the last
unimplemented piece of §7.2". Correctly staged, and the index as written is right — index-only
scannable for the refresh §7.2 describes, so no change is needed when the consumer lands. Note
that the same cached `vehicles` read closes A-113, so implementing it buys two fixes.

## Verdicts on pre-seeded findings

- **P-5 CONFIRMED, understated** — see A-105 (43–86 M rows/pass, not 10.8 M; no metric-leading
  index; and A-104's spurious-trip corruption on top of the staleness).
- **P-7 CONFIRMED on fact, PARTIAL on cost** — see A-121. Connection cost is negligible; the real
  issues are A-102 and the unobservable `skipped` outcome.
- **P-8 CONFIRMED** — see A-106. Policy DDL exists only in the plan document.
- **P-9 CONFIRMED** — see A-111.
- **P-10 REFUTED** — `readings_vehicle_ts` is **not** redundant and must not be dropped. Four
  statements need `(vehicle_id, ts-range)` with no metric predicate, which `readings_pk` cannot
  serve (Postgres 16 has no index skip-scan): `queries.py:41-47` FLEET's `latest` CTE (9,000 rows
  vs 864,000), `queries.py:185-199` SUMMARY, `rollup.py:64-73` CLOSE_STALE (metric tests sit
  inside an `OR` per kind, so nothing can be pushed down), `rollup.py:112-116` TRIPS `measured`.
  One correction to the premise: the comment at `queries.py:32-33` claiming DISTINCT ON "walks the
  `readings_vehicle_ts` index backwards" is **mechanically wrong** — that index has no `metric`
  column. The real gap is the opposite one: no metric-leading index exists, which is the root of
  P-5. Add `readings_metric_ts (metric, ts DESC) INCLUDE (vehicle_id, value)`.

## Coverage

Reviewed in full: all four `stream-processor/app/*.py`, its Dockerfile and requirements, all three
migrations, `db/migrate.sh`.

Could not assess: no runtime verification of any SQL (stack stopped per guardrail 5) — the three
conclusions most wanting an `EXPLAIN` are P-10's index question, A-105's scan volume, and the
TRIPS access path; each carries its exact command. psycopg3/psycopg_pool internals are from the
pinned version's documented behaviour, not from reading installed source. Dependency CVE status
for the four pins is **unverified**, not clean. `db/migrate.sh` reviewed manually at shellcheck
level — the `set -e`/`&&` idiom at :19 is safe, glob ordering at :27 is safe up to `999` but an
unpadded future `10_x.sql` would misorder silently, and the concurrent-migration race at :29/:39
is correctly closed by `schema_migrations`' primary key (recorded as a strength).

Zero tests exercise the processor or any SQL. Highest-value additions: `test_rollup_sql.py`
(testcontainers; catches A-102/103/104/107/108/116/117/118) and `test_processor_ack.py` (stub pool
and message, no containers; catches A-101/112/113/122). Cheapest of all: extend the static
assertion pattern at `tests/unit/test_fleet_scope.py:93,105` to `rollup.STATEMENTS`, asserting
every statement is time-bounded within a configured horizon — that would have caught P-5 at
review time with no database.
