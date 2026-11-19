# review-A2 — Phase 2 re-review of F2 (stream-processor, SQL, migration 004)

Reviewer **A2**. Re-review of the fixes made against `review/findings-A2.md`, against the diff —
`git diff -- services/stream-processor db/` plus untracked `db/migrations/004_…sql`,
`tests/unit/test_processor_ack.py`, `test_rollup_statements.py`, `test_rollup_sql.py`,
`processor_stubs.py` — not against `review/phase2-wave1/F2.md`.

All SQL claims below were verified in a throwaway `timescale/timescaledb:2.17.2-pg16`
(`docker run --rm`, port 15433, no volumes, removed afterwards). The 12 stopped Compose
containers and their volumes were not touched. Read-only git only. Nothing installed.

Baseline reproduced per `00-inventory.md` §3: `python -m pytest tests/ -q` → **300 passed,
5 skipped in 2.82s** (inventory baseline was 62 passed; the wave's other fixers have since
added tests). A2 slice alone: `tests/unit/test_processor_ack.py test_rollup_statements.py
test_rollup_sql.py` → **44 passed, 2 skipped in 0.19s**.

---

## Verdict table

| Finding | Verdict |
|---|---|
| **A-101** CRITICAL — no DLQ, 25 s outage destroys telemetry | **APPROVE** |
| **A-102** — advisory lock leaks on statement error | **APPROVE** |
| **A-103** — `alerts_one_open` discards criticals | **APPROVE** |
| **A-104** — sliding TRIPS window manufactures trips | **CHANGES REQUESTED** |
| **A-105** — TRIPS cannot complete in its 60 s interval (P-5) | **CHANGES REQUESTED** |
| **A-106** — compression/retention absent (P-8) | **APPROVE** |
| **A-107** — `weak_battery` never auto-closes | **APPROVE** |
| **A-108** — `dtc_events` upsert can never conflict | **APPROVE** |
| **A-111** — `chunk_time_interval` 1 day (P-9) | **APPROVE** |
| **A-127** — processor connects as the table owner | **APPROVE** |

Two CHANGES REQUESTED, both on the watermark/TRIPS axis, plus four test-quality items listed
in §CR at the end.

---

## A-101 — APPROVE

### The deviation: classification by SQLSTATE, not exception class — correct, and better than my fix

My fix text named exception classes (`OperationalError`/`PoolTimeout`/`InterfaceError` infra,
`DataError`/`ValidationError`/FK poison). The fixer's argument against it is sound and I accept
it: `readings` missing because the migrate Job has not finished is `42P01 undefined_table`,
which psycopg raises as `ProgrammingError`, so any allowlist built on exception classes invites
classifying `ProgrammingError` as poison and discarding the first telemetry of every cold start.
SQLSTATE is the server's own classification and gets this right by construction. It also keeps
`classify()` free of psycopg, which is what lets the 25 tests in `test_processor_ack.py` execute
in CI (which installs only `fc_common` + pytest). **This deviation is an improvement on the
finding's own fix and should be kept.**

### The poison set is right

`POISON_SQLSTATE_CLASSES = {"22"}` plus `POISON_SQLSTATES = {23502, 23503, 23514}`
(`main.py:80-91`), with **23505 deliberately absent**.

- Class 22 (data exception) — the value cannot be represented in its column. The processor
  issues no arithmetic in `handle()`, so the only reachable members are genuine payload defects
  (`22003` out of range, `22007`/`22008` datetime, `22P02` unparseable). Correct as poison.
- `23503 foreign_key_violation` — this is A-113's "one unseeded vehicle black-holes its data",
  and DLQ+`term()` is exactly what A-113 asked for.
- `23505 unique_violation` retrying is **right**, and necessary: the new `UPSERT_DTC` has a
  probe-then-insert race (`main.py:117-123`) whose only recovery is a retry, and the expected
  duplicates are absorbed by `ON CONFLICT`. A surviving 23505 is a race, not a property of the
  bytes.
- Everything unrecognised retries (`classify` → `RETRY_ACTION`). The asymmetry is correct:
  mistaking infra for poison destroys data, mistaking poison for infra costs redeliveries.

Residual, recorded as a note rather than a required change: between `001` committing and `002`
committing inside one `migrate.sh` run, `readings` exists but `vehicles` is empty, so a batch
landing in that sub-second window takes `23503` → DLQ + `term()`. It is the same class of
cold-start hole the SQLSTATE deviation was designed to avoid, one migration later. The window is
tiny and the pool opens with `wait=True, timeout=60` before `consume()` starts, so I am not
blocking on it; it belongs in whatever closes A-113 properly.

### A failed DLQ publish naks rather than terms — confirmed

`main.py:280-297`. On `_to_dlq()` returning `False` the code increments
`DLQ{reason="dlq_unavailable"}`, recomputes `delay = _infra_backoff(attempt)`, falls through to
`BATCHES{outcome="error"}` and `msg.nak(delay=delay)` — it does **not** term. `classify()`
returns `0.0` for the DLQ case precisely so this path has to set its own delay, which it does.
`test_poison_stays_on_the_stream_when_the_dlq_will_not_take_it` asserts
`msg.termed is False and msg.naks[0] > 0`. This is the data-safety invariant and it holds.

F1's `discard=OLD` on `TELEMETRY_DLQ` (`ingest-api/app/main.py:_dlq_stream_config`) is what makes
this safe: with `discard=NEW` a full DLQ would wedge the consumer on the one batch the DLQ exists
to clear. I concur with F2's reading of F1's policies; no objection.

Subject agreement verified independently: `ingest.settings.dlq_subject == "TELEMETRY_DLQ"` and
`processor.settings.dlq_subject == "TELEMETRY_DLQ"`, pinned by
`test_the_dlq_subject_matches_the_stream_ingest_declares`. `TELEMETRY_DLQ` is a single subject
token and so cannot be captured by the `TELEMETRY.*` filter.

### `max_deliver` 5 → 1000: the retry budget

Naive arithmetic from the shipped `_infra_backoff` (`1,2,4,8,16,32` then capped at 60):

```
sum = 1+2+4+8+16+32 + 994*60 = 63 + 59,640 = 59,703 s = 16.58 h
```

So the **16 h figure in `settings.py:38` is arithmetically right**, but the sentence around it —
"~16 hours, comfortably past the stream's 24 h max_age, which is the real limit" — is backwards:
16.6 h is *less* than 24 h, so `max_deliver` is the binding constraint and `max_age` never
arrives. **B2's cross-review supersedes my number**: once `ack_wait` (30 s) is shorter than the
capped backoff (60 s), a delivery is consumed by ack-wait expiry rather than by the nak delay, so
the effective per-delivery cost is ~30 s and the budget is ~8 h, bounded in practice by the
stream's `max_bytes` (~4 h at 50 cars) rather than by `max_age`. I have no conflict with B2 here
— its figure is the correct one and mine is a loose upper bound. The lead has already accepted
the comment correction; I concur and do not duplicate it as a CR.

Nothing else assumes the old value. `grep -rni max_deliver` over code and manifests finds exactly
one functional consumer, `main.py:318`. No KEDA ScaledObject, Deployment or Compose service
references it. One stale document: **`docs/TECHNICAL_PLAN.md:326` still reads
`max_deliver 5`** — see CR-6.

Cross-team flag, not resolved here (B2 owns it): `max_deliver` 1000 with `ack_wait_seconds: 30`
and no `msg.in_progress()` (A-112, deliberately untouched) means a batch that overruns ack_wait is
redelivered *while this replica is still processing it*, and the worst case for that duplicate
work moves from 5 deliveries to 1000. Readings are idempotent so this is a resource question, not
a correctness one, but it is a 200× change in the bound and B2 should see it next to its
`num_ack_pending` requirement.

Residual A-101 gap, noted not blocked: after the budget is exhausted JetStream still stops
delivering silently — nothing subscribes to
`$JS.EVENT.ADVISORY.CONSUMER.MAX_DELIVERIES.*`. My own fix item (3) asked only for the DLQ
stream and `processor_dlq_total`, both delivered, so this is scope I did not require. It is the
one remaining path by which telemetry disappears without a record, now ~1000× later.

Also noted: `msg.nak()` and `msg.term()` are still unguarded, so a NATS hiccup inside `_reject`
escapes the `for msg in msgs` loop and unwinds `consume()`. That is A-120, listed as deliberately
untouched; the new code widens the surface slightly (`_to_dlq` catches everything, but `term()`
does not).

---

## A-102 — APPROVE

`rollup.py:289` is `pg_try_advisory_xact_lock` and the `try/finally` + `pg_advisory_unlock` are
gone. `pool.connection()` wraps the body in one transaction (psycopg3 is non-autocommit by
default), so the lock is held for the whole pass and released by COMMIT *or* ROLLBACK.

Verified both directions, real output:

```
===== A-102: xact lock after a rollback =====
 advisory_locks_after_the_timed_out_pass
                                       0
BEGIN
 next_pass_gets_the_lock
 t
ERROR:  division by zero
ROLLBACK
 advisory_locks_after_error
                          0
BEGIN
 and_the_pass_after_that
 t
===== the PRE-FIX session lock, same failure =====
BEGIN
 session_lock
 t
ERROR:  division by zero
ERROR:  current transaction is aborted, commands ignored until end of transaction block
ROLLBACK
 advisory_locks_still_held
                         1
```

The pre-fix path reproduces the finding exactly: `pg_advisory_unlock` fails with *"current
transaction is aborted, commands ignored"* — the masking A-102 describes — and **1 lock is still
held after rollback**. The fix leaves **0** and the next two passes both acquire it. No
regression.

Test coverage is structural (`test_the_pass_holds_a_transaction_scoped_lock` asserts
`pg_try_advisory_xact_lock` present and `pg_advisory_unlock` absent from `inspect.getsource`) and
it executes. The behavioural test lives in the always-skipped file, but the structural assertion
cannot regress silently, which is what matters for this finding.

---

## A-103 — APPROVE

`OPEN_ALERT` (`main.py:152-161`) escalates in place with a symmetric guard and `RETURNING
alert_id`; the counter reads `cur.rowcount` and appends to `recorded` only when non-zero
(`main.py:203-209`). Verified against the shipped statement text (extracted from the module, not
retyped):

```
=== A-103: in-place escalation ===
-- 1. open a sustained warn at T-40s (expect 1 row => counter +1)
 alert_id
        2
-- 2. single-sample critical arrives (expect 1 row => escalation counted)
 alert_id
        2
 severity |       detail       | opened_at_is_original | opened_at_preserved | open_rows
 critical | {"coolant_c": 125} | t                     | t                   |         1
-- 3. a later WARN must NOT downgrade (expect 0 rows)
 alert_id
(0 rows)
-- 4. a repeat CRITICAL must NOT re-count (expect 0 rows)
 alert_id
(0 rows)
 total_alert_rows | severity
                1 | critical
```

All three required properties hold:

- **A later warn cannot downgrade an open critical.** Step 3 returns 0 rows and the row stays
  `critical`. The guard `alerts.severity = 'warn' AND EXCLUDED.severity = 'critical'` is
  symmetric, so the only permitted transition is warn→critical.
- **`opened_at` is preserved.** `opened_at` is absent from the `SET` list; step 2 confirms it is
  still the warn's timestamp (`opened_at_is_original = t`, and it is still >30 s old). The
  incident keeps the time it began, and `alert_id` stays `2` so the API's alert identity is
  stable across the escalation.
- **The counter moves only on real table changes.** Steps 3 and 4 both return 0 rows, so a
  refused escalation and a repeat critical are both uncounted.
  `test_only_alerts_the_database_accepted_are_counted` asserts the Python half with `rowcount`
  0 and 1, and it executes.

`SUSTAINED_OVERHEAT` and `WEAK_CHARGING` keep `DO NOTHING` (`rollup.py:67,88`), which is correct
and consistent: a rollup-generated warn must not be able to downgrade a critical either.

Two minor notes, neither blocking. The escalation overwrites `detail` with the critical's payload,
so the sustained rule's `peak_c`/`samples` context is lost from the open row (visible above:
`{"coolant_c": 125}`). And `processor_alerts_opened_total{kind="overheat"}` legitimately
increments twice for one incident — a real table change, but the metric is named "opened".
Keeping `alerts_one_open` unchanged in 004 is the right call and the migration header now says so
instead of falsely claiming the fix.

---

## A-104 — CHANGES REQUESTED

### The defect itself is genuinely fixed, and I reproduced both sides

A 40-minute trip, the same data through the pre-fix statement with the window edge advancing, then
through the shipped statement with the watermark advancing the same way:

```
######## S2: the SAME data through the PRE-FIX statement, window edge advancing
       window       | trip_rows | summed_km
 6 hours 40 minutes |         1 |      6.67
 6 hours 20 minutes |         2 |     11.65
 6 hours 10 minutes |         3 |     14.97
 6 hours            |         4 |     16.63
 5 hours 55 minutes |         5 |     17.44

######## S3: same data, NEW statement, watermark advancing the same way
 trip_rows | summed_km |              min
         1 |      6.67 | 2026-11-18 21:16:14.299425+00
 trip_rows_after_5_passes | summed_km
                        1 |      6.67
```

That is A-104 confirmed empirically (one real trip → 5 rows and 17.44 km of multi-counted
`distance_today_km`) and closed by the fix (1 row, 6.67 km, stable over 5 passes). The verify
A-104 asked for also passes directly:

```
######## A-104 / S1: 20-min trip ended 10 min ago, 5 passes (NEW statement)
 pass | trip_rows |        earliest_start         | wm_age_min
    1 |         1 | 2026-11-19 03:16:14.070789+00 |         10
    2 |         1 | 2026-11-19 03:16:14.070789+00 |         10
    3 |         1 | 2026-11-19 03:16:14.070789+00 |         10
    4 |         1 | 2026-11-19 03:16:14.070789+00 |         10
    5 |         1 | 2026-11-19 03:16:14.070789+00 |         10
```

And the declared trade — drop a tail-only session rather than insert it truncated — is real:

```
######## S4: tail-only session (start before scan_from) is DROPPED, not truncated
 new_stmt_rows
             0
 prefix_rows |       prefix_start
           1 | 2026-11-18 21:46:19.44+00
```

**That trade is what A-104 asked for.** My fix (a) says in terms "replace the `lag(ts) IS NULL`
branch with a `NOT EXISTS` probe … **so a truncated session is simply not a start**". Dropping it
is the intended semantics, it is consistent with plan §6.3 (which defines a session by ≥180 s of
`rpm = 0` separation and says nothing about scan windows), and it is strictly better than the
pre-fix behaviour of inserting a row whose `started_at` is an artefact of the clock. The session
does reappear whole once the watermark permits, because a trip that is recorded while in progress
pins the watermark at its own `min(started_at)` — verified by
`test_the_watermark_does_not_advance_past_a_trip_in_progress`'s property, which I confirmed
holds (`wm_age_min = 10`, i.e. the watermark sits at the completed trip's end, never past a live
start).

### CR-1 — declared behaviour change 2 is wrong about the >12 h drive

F2 declares: *"A drive longer than `MAX_SCAN_HOURS` (12) with no 180 s stop is never recorded."*
That is true only for a drive the rollup never saw while it was young:

```
######## S5: a 13-hour drive with no 180 s stop
 rows_for_13h_drive
                  0
-- now the realistic progression: the row WAS captured while the drive was young
 rows | ended_at_hours_ago | distance_km
    1 |               12.0 |          50
```

In the realistic progression — the row is inserted at hour 1 and updated every pass — the drive is
**recorded truncated at the 12 h horizon and then silently frozen**: once `scan_from` passes the
start, `bool_or(is_start = 1)` drops the session from `bounds`, so the existing `trips` row stops
being updated and keeps an `ended_at` 12 h stale and a `distance_km` frozen at its hour-12 value
while the car is still driving. `distance_today_km` then under-counts instead of over-counting.
This is the shape of defect A-104 was filed about (a truncated trip row the KPI sums), just
single-rowed rather than multiplied, and the residual belongs to A-117. Required: correct the
declared change, and either record the drop (a counter, or `ended_at = NULL` per A-117) or accept
it explicitly in the write-up. Do not ship a sentence that says "never recorded" when the common
case is "recorded wrong".

### CR-2 — the watermark clamp pulls the watermark *forward*, so an idle fleet sits at the 12 h floor

`ADVANCE_TRIPS_WATERMARK` wraps its result in `greatest(…, now() - INTERVAL '12 hours')`
(`rollup.py:256`), and `greatest` ignores NULLs in Postgres, so the watermark is *always* dragged
up to `now() - 12 h` whenever real data would put it further back:

```
######## S6: watermark floor — idle fleet / stale completed trip
 wh_age_hours
        12.00
######## S7: fresh DB, no trips at all
 wm_age_hours
         6.00
```

Two consequences. (i) Any fleet whose newest completed trip is older than 12 h — an overnight
idle period, a weekend, a restart after a gap — scans a permanent **12 h** window, i.e. **2× the
6 h fixed window A-105 was filed against**, every 60 s, forever. (ii) The forward drag is also
what makes CR-1 unrecoverable: it guarantees `scan_from` eventually passes any start older than
12 h, so a long drive can never come back into view.

This is the same conclusion B2 reached from the other direction, and I concur with it and with
the lead's decision. **My measurement bears on the choice and supports the per-vehicle watermark,
with one addition: per-vehicle alone is not sufficient.** The per-vehicle watermark removes the
fleet-wide coupling (one faulted car no longer widens the window for the other 49 — and
`vehicle-sim/app/model.py:98` means an overheating car never parks, so the documented
`./fc.sh fault overheat` demo triggers exactly that), but it does not touch the per-sample cost
measured in A-105 below, which is what breaks the 30 s timeout. Both have to land together, and
since 004 is uncommitted, `rollup_state` should be amended in place to
`(name, vehicle_id, watermark, updated_at)` with the primary key on `(name, vehicle_id)` rather
than needing a 005. Flagging one consequence for whoever writes it: a per-vehicle watermark
needs an upsert, so `fleet_writer` will need `INSERT ON rollup_state`, which 004 deliberately
withholds (`004:284-287`) — that grant has to change in the same amendment.

---

## A-105 — CHANGES REQUESTED

This is the most important result in the re-review. The watermark, the metric-leading index and
the `s.metric IN (…)` join filter are all real improvements, and the index is used. But the
statement as shipped **cannot complete inside the `statement_timeout` the same fix added**, at the
scale the project targets, and when it fails it takes the whole rollup with it and cannot
self-heal.

### Measured: TRIPS is 15.8 s per pass at 50 cars; everything else in the pass is 35 ms

Seeded 50 vehicles × 1 Hz × 60 minutes of `rpm`/`speed`/`coolant_temp` (540,150 rows, 180,050 of
them `rpm`), watermark at `now() - 50 minutes`, then ran the pass exactly as `run_once` issues it
— advisory lock, `set_config('statement_timeout','30s',true)`, the six statements in one
transaction:

```
Time: 0.262 ms            -- set_config('statement_timeout','30s',true)
-- statement: sustained_overheat   INSERT 0 0   Time: 12.663 ms
-- statement: weak_charging        INSERT 0 0   Time:  2.324 ms
-- statement: close_stale          UPDATE 1     Time: 17.671 ms
-- statement: clear_stale_dtc      UPDATE 1     Time:  2.685 ms
-- statement: trips                INSERT 0 0   Time: 15810.606 ms (00:15.811)
-- statement: trips_watermark      UPDATE 0     Time:  1.728 ms
COMMIT                                          Time:  5.601 ms
```

**15.8 s of a 60 s period, for one hour of telemetry.** The five other statements total 37 ms.
The cost is ~0.31 s per minute of scan window at 50 cars, so the 30 s budget is exhausted at a
~95-minute window — and the window is as wide as the longest drive currently in progress
fleet-wide. The sim parks every 15–40 min, which is the 40–50 minute window I measured; a single
longer drive, or the faulted car that never parks, crosses the budget.

The cost scales with **window width, not retention**. Adding 540,050 further `rpm` rows entirely
outside the window (4× the retained history, same 51-minute watermark) moved it only 15.8 s →
16.1 s, so the chunk-exclusion problem below is real but cheap.

### Measured: at the watermark 004 itself seeds, the timeout fires and the failure is self-sustaining

```
##### the pass, exactly as run_once issues it: one transaction, statement_timeout 30s
-- sustained_overheat   INSERT 0 0   Time: 7.817 ms
-- weak_charging        INSERT 0 0
-- close_stale          UPDATE 1     Time: 18.288 ms
-- clear_stale_dtc      UPDATE 0     Time: 3.177 ms
-- trips
ERROR:  canceling statement due to statement timeout
Time: 30014.110 ms (00:30.014)
-- trips_watermark
ERROR:  current transaction is aborted, commands ignored until end of transaction block
ROLLBACK
##### after the pass: was the auto-close that SUCCEEDED before TRIPS retained?
   kind   | closed
 overheat | f
 wm_age_min
        301
```

Read that carefully. `close_stale` **succeeded** — `UPDATE 1`, it closed the stale overheat alert
— and then the rollback threw it away: `closed = f`. `trips_watermark` never ran, so the watermark
is still 301 minutes old, so **the next pass does exactly the same thing**. The outcome is a
permanent rollup outage in which no alert opens, no alert closes, no DTC episode clears and no
trip is recorded, with `PASSES{outcome="error"}` as the only signal — and A-121's
`processor_rollup_last_success_seconds` gauge, which would have made it visible, is not in this
wave.

**This is reachable on first deployment, not as an edge case.** Migration 004 seeds
`rollup_state` at `now() - INTERVAL '6 hours'` (`004:48-50`) precisely so the first pass behaves
like the old statement. On a database with history — and §15 says 50-car runs have already
happened — the first pass after the migration therefore scans 6 hours. Measured at the 6 h
watermark with only 120,100 `rpm` rows in the window, TRIPS took **11.08 s**; a real 6 hours of
50-car data holds 1,080,000 `rpm` rows, 9× more, which puts the first pass around 100 s against a
30 s timeout. The three constants `MAX_SCAN_HOURS = 12` (→ ~230 s), the 6 h seed (→ ~100 s) and
`STATEMENT_TIMEOUT = "30s"` are mutually inconsistent at the target scale.

Note that the pre-fix code had no `statement_timeout`: TRIPS was merely slow and the alert
statements still committed at the end of the pass. The fix converts "trips go stale" (A-105's own
diagnosis) into "all rollups stop permanently, and the state that would let them restart is
rolled back with them". That is a regression in its own right, and it is the half of A-110 that
the fixer took without the half — one transaction per statement — that makes it safe. A-110 is
listed as deliberately untouched; adding `statement_timeout` without it is not a free change.

### Root causes, from `EXPLAIN (ANALYZE, BUFFERS)`

1. **`is_start` is evaluated twice per row.** The plan carries `SubPlan 1` *and* `SubPlan 2`,
   each `loops=11560` for an 11,560-row window, because `gaps.is_start` is referenced twice
   downstream — `sum(is_start) OVER (…)` in `sessions` and `bool_or(is_start = 1)` in `bounds` —
   and Postgres inlines the CTE rather than materialising it. The `WindowAgg` node where the
   SubPlans fire accounts for 1,009 ms of a 1,018 ms statement: **~96% of the runtime, doubled
   for no benefit.**

2. **The probe cannot use `vehicle_id` as an index key.** The chosen path is
   `Index Only Scan using …_readings_metric_ts` with
   `Index Cond: (metric = 'rpm' AND ts < r_1.ts AND ts >= r_1.ts - '00:03:00')` and
   `Filter: (value > 400 AND vehicle_id = r_1.vehicle_id)`. The new
   `readings_metric_ts (metric, ts DESC)` index is index-only-covering, so the planner prefers it
   over `readings_pk (vehicle_id, metric, ts)` — and then each probe scans the whole
   **cross-fleet** 180-second window and discards the other vehicles afterwards. At 20 vehicles /
   0.2 Hz that is `Rows Removed by Filter: 10`; at 50 vehicles × 1 Hz it is up to 9,000 index
   entries per probe. So the index A-105 asked for is, for this statement, actively mis-chosen.

3. **The watermark bound is a Join Filter, not a chunk-exclusion condition.**
   `Nested Loop … Join Filter: (r_1.ts > GREATEST(COALESCE(max(rollup_state.watermark) -
   '00:10:00', now() - '12:00:00'), now() - '12:00:00'))` with
   `Rows Removed by Join Filter: 190060`, and the inner `Append` returning `rows=201620` — the
   statement reads every retained `rpm` row in the hypertable and filters afterwards, across all
   13 chunks including the 4 compressed ones. Measured cost of this is small (~0.3 s for 540k
   extra rows, above), so it is the least urgent of the three, but it means the watermark narrows
   nothing at the scan level and the `MAX_SCAN_HOURS` backstop provides no pruning either.

### CR-3 — the fix, verified: keep `lag()` for every row and probe only at the window edge

The correlated probe only needs to answer one question that `lag()` cannot: *is the earliest
in-window sample a true session start, or merely the tail of a session that began before
`scan_from`?* That is one row per vehicle per pass, not every row. Keeping `lag()` for all rows
and firing the probe only where `lag(ts) IS NULL` preserves A-104's semantics exactly — the
probe still makes the session start a property of the data, and the `> 180 s` gap test is
unchanged — while cutting the probe count from ~306,000 to ~50.

I verified this against the shipped statement on identical data, 50 cars:

| watermark | shipped TRIPS | `lag()` + edge-only probe | output |
|---|---|---|---|
| `now() - 50 minutes` | **5,830 ms** | **308 ms** | identical: 50 rows, same `started_at` |
| `now() - 6 hours` (004's seed) | **11,080 ms** | **414 ms** | identical: 100 rows, same `started_at` |

**19–27× faster, byte-identical output.** Extrapolated to a real 6 h of 50-car data this is ~3.7 s
against ~100 s, which is the difference between the pass fitting in its period and the rollup
never starting. The shape is:

```sql
lagged AS (
    SELECT vehicle_id, ts,
           lag(ts) OVER (PARTITION BY vehicle_id ORDER BY ts) AS prev_ts
    FROM running
),
gaps AS (
    SELECT vehicle_id, ts,
           CASE
             WHEN prev_ts IS NOT NULL
               THEN CASE WHEN ts - prev_ts > INTERVAL '180 seconds' THEN 1 ELSE 0 END
             WHEN EXISTS ( <the existing correlated probe, unchanged> ) THEN 0
             ELSE 1 END AS is_start
    FROM lagged
)
```

Note this is *not* a return to `lag(ts) IS NULL` meaning "start" — that is the A-104 defect. The
`IS NULL` case is precisely where the probe is consulted. The fixer's comment at `rollup.py:159`
("the probe subsumes the `lag` test") is true but costs 96% of the statement to exercise.

### CR-4 — the remaining constants must be made consistent

With CR-3 landed, `MAX_SCAN_HOURS = 12` still implies a ~10 s pass on a real 12 h window and
still carries CR-2's forward drag. Required, alongside the per-vehicle watermark: pick
`MAX_SCAN_HOURS` from the measured per-minute cost and the `statement_timeout` (2–3 h leaves
real headroom), stop `greatest()` dragging the watermark forward past real data, and state the
arithmetic that ties the three constants together so the next change cannot break it silently.
Also move `trips_watermark` out of the statement list that a TRIPS failure aborts, or give each
statement its own transaction per A-110 — as shipped, the one statement that could let the system
recover is guaranteed to be rolled back by the failure it needs to recover from.

### What is genuinely fixed in A-105, and should be kept

`s.metric IN ('speed', 'coolant_temp')` in `measured` (`rollup.py:222`) is confirmed in the plan
as `Filter: (metric = ANY ('{speed,coolant_temp}'::text[]))` and removes the 80% discard.
`readings_metric_ts` is used — `Index Only Scan using …_readings_metric_ts, Index Cond: (metric =
'rpm')`, no `Seq Scan` on an uncompressed chunk for the `running` scan. P-10 stays refuted: both
indexes are needed and neither was dropped. `set_config('statement_timeout', %s, true)` is
correctly SET LOCAL and correctly parameterised, and `exc.add_note(f"rollup statement {name!r}
failed")` does name the failing statement (requires Python ≥3.11; the Dockerfile is
`python:3.12-slim`, so that is fine). The problem is not the timeout — it is that the statement
cannot meet it.

---

## A-106 — APPROVE

Applied all four migrations with `db/migrate.sh` in the container, then inspected:

```
 job_id |              proc_name              |      hypertable_name       | schedule_interval
   1000 | policy_compression                  | readings                   | 01:00:00
   1001 | policy_retention                    | readings                   | 1 day
   1002 | policy_refresh_continuous_aggregate | _materialized_hypertable_3 | 00:01:00
   1003 | policy_retention                    | _materialized_hypertable_3 | 1 day
   1004 | policy_refresh_continuous_aggregate | _materialized_hypertable_4 | 01:00:00
   1005 | policy_retention                    | _materialized_hypertable_4 | 1 day
   1006 | fleet_prune_history                 |                            | 1 day
```

`policy_compression`, `policy_retention`, `policy_refresh_continuous_aggregate` and
`fleet_prune_history` all present, which is the `test_policies_exist` assertion; `readings_1m`
and `readings_1h` both exist as continuous aggregates; `compress_segmentby = 'vehicle_id, metric'`
is what §5.2's narrow-row justification requires (A-129's dependency is now discharged).
`compress_after` 24 h sits well above the sim's 30-minute buffer, so a backfill never
decompresses a chunk, as the finding asked. Retention for the two flat tables is handled by
`fleet_prune_history` on the same job scheduler — the half §5.2 missed, correctly identified as
needing a user-defined action because neither `alerts` nor `dtc_events` can become a hypertable
without losing its `BIGSERIAL` key.

The hierarchical `readings_1h` re-weights `avg` by the per-minute sample count
(`sum(avg * n) / nullif(sum(n), 0)`), which is right — averaging an average would weight a
3-sample minute like a 60-sample one.

Two notes, neither blocking. `fleet_prune_history` ignores its `config JSONB` parameter and
hardcodes `90 days`/`365 days` in the body, so the retention cannot be retuned without a new
migration; taking `keep` from `config` would cost one line. And `fleet_prune_history`'s three
`DELETE`s are unbounded in row count — a first run against a large backlog is a long transaction
on the highest-churn tables; a `LIMIT`-batched loop would be kinder, though at this scale it does
not matter yet.

### Migration 004 re-runnability — verified independently, including the case the fixer did not test

```
RUN 1 (migrate.sh):  apply 001 / 002 / 003 / 004  → migrate: up to date, exit 0
RUN 2 (migrate.sh):  skip 001 / skip 002 / skip 003 / skip 004 → migrate: up to date, exit 0
RUN 3 (004 applied DIRECTLY, bypassing the filename guard, --single-transaction) → EXIT=0
```

After RUN 3 the state is unchanged — still **7** jobs at `job_id >= 1000` (one of each, no
duplicate `fleet_prune_history`) and still **1** row in `rollup_state`, so the
`ON CONFLICT (name) DO NOTHING` seed did not reset a live watermark. The `DO` block guarding
`add_job` on `timescaledb_information.jobs.proc_name` is what makes the job idempotent, and
`if_not_exists => TRUE` covers the policies (`NOTICE: … already exists, skipping`).

I also tested the case F2's report does not cover, which is the realistic replay: re-applying 004
on a database that **already has compressed chunks**, where `ALTER TABLE … SET
(timescaledb.compress, …)` is the statement most likely to refuse.

```
=== re-apply 004 with COMPRESSED CHUNKS present (the realistic replay) ===
EXIT=0
--- jobs after ---   7
--- rollup_state --- 1
```

Clean. The claim holds, and the `WITH NO DATA` note about continuous aggregates inside
`--single-transaction` is correct — both caggs created inside the transaction without complaint.

The two dedupe `UPDATE`s (`004:77-106`) are no-ops on a database that never ran the broken upsert
and are correctly ordered: carry the newest `last_seen` onto the earliest open episode first,
then retire the rest at their own `last_seen`, so the partial unique index can be created
afterwards. Both are idempotent (`d.last_seen < a.newest` and `d.first_seen > a.keep_first` are
both false on a second run).

---

## A-107 — APPROVE

The `weak_battery` branch of `CLOSE_STALE` (`rollup.py:112-119`) now carries the engine-running
`EXISTS`, so the close condition is no longer strictly weaker than the open condition. Verified,
with the pre-fix statement on the same data as a control:

```
===== A-107: weak_battery auto-close =====
-- 60s of 12.0 V @ 1800 rpm ending 7 min ago, then 350 s of 12.6 V @ 0 rpm up to now
     kind     | closed
 weak_battery | t
-- regression control: the PRE-FIX close statement on the first dataset
  which  | closed
 PRE-FIX | f
```

The defect is genuinely exercised: pre-fix `closed = f` (the alert pins open forever on a healthy
12.6 V resting battery, and `alerts_one_open` then blocks every future `weak_battery` alert for
that vehicle), fixed `closed = t`. That is exactly the verify A-107 asked for.

### Keeping `e.ts = r.ts` is my intent, not a half-fix — confirmed

A-107's own fix text names the equality join (`AND e.ts=r.ts`) and says "factored with A-109's
tolerance join". The fixer implemented that and documented the coupling at `rollup.py:99-101`
("A-109 replaces both with a tolerance join; they must keep matching, so they change together"),
and `test_close_stale_mirrors_the_condition_that_opens_weak_battery` asserts the two statements
agree structurally. Confirmed as intended. A-109 must change both together.

**One thing A-109's write-up does not say, which this fix makes true and which the lead should
carry into A-109's scope.** A-109 describes the open-side failure as the alert "silently stopping
existing". The close side's failure mode is the inverse and worse: with per-metric timestamp skew
the nested `EXISTS` matches nothing, `NOT EXISTS` is satisfied, and `CLOSE_STALE` **closes a
weak_battery alert while the charging fault is live**. Failing to open an alert is a missed
detection; closing a live one is a false all-clear on the operator's inbox. Proof, using exactly
the seeding pattern the fixer's own test uses — two autocommitted statements, so `now()` differs
between them by microseconds:

```
 exact_ts_matches | distinct_ts | rows
                0 |         462 |  462
```

462 rows, 462 distinct timestamps, **0 exact-timestamp matches**. Today this is latent, because
`vehicle-sim/app/main.py` computes one `datetime.now()` per tick and stamps all ten metrics with
it, so the sim always aligns. It becomes live the moment a real ELM327 reader lands, which plan
§5.1 presents as "a swap of the reader, not a rewrite". This raises my own severity assessment of
A-109 from MEDIUM; it should be treated as the next wave's priority in this file.

The same measurement is also why the fixer's control test is broken — see CR-5.

---

## A-108 — APPROVE

`UPSERT_DTC` (`main.py:124-135`) keys on the open episode via 004's
`dtc_events_open (vehicle_id, code) WHERE cleared_at IS NULL`, with the `WHERE NOT EXISTS` guard
covering the redelivery-after-clear case the episode target cannot. `CLEAR_STALE_DTC`
(`rollup.py:131-141`) is new and closes an episode after 5 minutes without `mil_on >= 1`.
Verified against the shipped statement text, all four properties:

```
===== A-108: one dtc_events row per episode =====
 rows | one_first_seen | span_s
    1 | t              |     60
-- clear the episode (no mil_on in 5 min), then the code returns
 cleared | total
       1 |     1
-- and the SAME batch redelivered must not duplicate
 total | open
     2 |    1
-- an episode is NOT cleared while the lamp is on
 still_open
          1
```

Three upserts at ascending timestamps → **one row**, one `first_seen`, a 60 s `first_seen`→
`last_seen` span. That is the verify A-108 asked for (`first_seen` = first, `last_seen` = third).
The clear fires, the returning code opens a *new* episode (total 2, open 1), a redelivery of that
same batch does not duplicate it, and an episode is not cleared while `mil_on` is present. The
`GREATEST(dtc_events.last_seen, EXCLUDED.last_seen)` keeps the update monotonic under
out-of-order redelivery.

`CLEAR_STALE_DTC` costs 2.7 ms in the measured pass, so it adds nothing material.

### The removed `dtc_events_stale` index — confirmed, nothing needs it

`grep -rn last_seen` over all `.py`/`.sql`/`.js`/`.yaml` in the repo: the only references to
`dtc_events.last_seen` are 001's column definition, 004's dedupe `UPDATE`s, `UPSERT_DTC`'s
`GREATEST`, and comments. The `last_seen` in `fleet-api/app/queries.py:85` and
`web-ui/public/app.js` is an unrelated alias for `max(l.ts)` over `readings`. **No statement
filters, joins or orders on `dtc_events.last_seen`**, and both the upsert and `CLEAR_STALE_DTC`
reach their rows by primary key or by `dtc_events_open`. Removing a partial index on a column
nothing predicates on is correct, and on the one table A-108 exists to stop over-writing it is
the right instinct. 004's comment at `:108-112` states the reasoning accurately.

---

## A-111 — APPROVE

```
      hypertable_name       | time_interval
 readings                   | 02:00:00
```

`set_chunk_time_interval('readings', INTERVAL '2 hours')` applied; `time_interval` is 2 h, which
satisfies `test_chunk_interval_is_sized_for_the_target_fleet`'s `<= 4 hours`. 001's comment is
amended (`001:34-39`) to point at 004 and to explain why the literal is left as written, which is
the right call given `migrate.sh` tracks by filename with no checksum (A-123) — editing 001 in
place would be silently ignored on every existing database.

Note for the write-up, not a change: `set_chunk_time_interval` affects **new** chunks only, as the
migration says. An existing database keeps its 1-day chunks until they age out of the 7-day
retention, so A-105's chunk-granularity argument still sees day chunks for the first week after
004 lands. That interacts with CR-3/CR-4: the first week after deployment is the *worst* case for
TRIPS, not the best.

---

## A-127 — APPROVE

### The grants are right

```
    rolname     |        tbl        | sel | ins | upd | del | trunc
 fleet_writer   | alerts            | t   | t   | t   | f   | f
 fleet_writer   | dtc_events        | t   | t   | t   | f   | f
 fleet_writer   | readings          | t   | t   | f   | f   | f
 fleet_writer   | rollup_state      | t   | f   | t   | f   | f
 fleet_writer   | schema_migrations | f   | f   | f   | f   | f
 fleet_writer   | trips             | t   | t   | t   | f   | f
 fleet_writer   | vehicles          | t   | f   | f   | f   | f
 grafana_ro     | <all seven>       | t   | f   | f   | f   | f
 fleet_exporter | <all seven>       | f   | f   | f   | f   | f
```

No DELETE and no TRUNCATE anywhere for `fleet_writer`; no INSERT on `vehicles`, `rollup_state` or
`schema_migrations`; `grafana_ro` read-only across the schema including the caggs' materialisation
hypertables (which a per-view GRANT would have missed); `fleet_exporter` sees no table data at
all. `rolsuper`/`rolcreatedb`/`rolcreaterole`/`rolbypassrls` are all false for the three new roles.

Functionally sufficient — I ran **every statement the processor issues** as `fleet_writer` via
`SET ROLE` in one transaction:

```
 current_user   | fleet_writer
 got_lock       | t                      -- pg_try_advisory_xact_lock
 set_config     | 30s                    -- SET LOCAL statement_timeout
INSERT 0 1                               -- INSERT_READINGS
 alert_id | 1                            -- OPEN_ALERT ... RETURNING
INSERT 0 1                               -- UPSERT_DTC
UPDATE 0 / UPDATE 0                      -- CLOSE_STALE / CLEAR_STALE_DTC
INSERT 0 1                               -- TRIPS upsert
UPDATE 1                                 -- ADVANCE_TRIPS_WATERMARK
COMMIT
ERROR:  permission denied for table readings       -- TRUNCATE readings
ERROR:  permission denied for table readings       -- DELETE FROM readings
ERROR:  permission denied for table rollup_state   -- INSERT INTO rollup_state
ERROR:  must be owner of table readings            -- ALTER TABLE ... DISABLE ROW LEVEL SECURITY
ERROR:  must be owner of index readings_metric_ts  -- DROP INDEX
```

That is the verify A-127 asked for (`has_table_privilege('fleet_writer','readings','TRUNCATE')`
false, and a run still writes). I also confirmed the two cases a hypertable GRANT can miss:
`fleet_writer` can insert into a **brand-new chunk** (grants propagate to chunks created later)
and into a region covered by an **already-compressed chunk**. Both succeeded.

### Correction required to the migration's own security claim

`004:252-259` states the roles "are created LOGIN with a NULL password, which cannot authenticate
under scram-sha-256 (the auth method the postgres base image configures whenever
POSTGRES_PASSWORD is set)". That is true for *remote* connections only. The image's `pg_hba.conf`
is:

```
local   all             all                                     trust
host    all             all             127.0.0.1/32            trust
host    all             all             ::1/128                 trust
host all all all scram-sha-256
```

and a NULL-password LOGIN role therefore authenticates over loopback with no credential at all:

```
$ psql -h 127.0.0.1 -U fleet_writer -d fleet -tAc "select current_user"
fleet_writer
```

This is **not a new vulnerability** — the same `trust` lines already hand out the superuser
`fleet` to anything inside the timescaledb pod, so `fleet_writer` is strictly less than what was
already reachable there. But the comment overstates the protection and should be corrected, and
it has a useful corollary for Wave 2: the postgres_exporter sidecar at
`deploy/k8s/base/timescaledb.yaml:112-125` connects over `127.0.0.1` and can therefore be
repointed at `fleet_exporter` with **no password and no new Secret key**.

### The roles are created but unused — exactly what Wave 2 must do

Confirmed by grep: `fleet_writer`, `grafana_ro` and `fleet_exporter` appear **nowhere** outside
migration 004. Every consumer still uses `POSTGRES_USER` (= `fleet`, the superuser and table
owner):

| Consumer | Where | Change needed |
|---|---|---|
| stream-processor | `deploy/k8s/base/processor.yaml:55-56`, `deploy/compose/docker-compose.yml:125` | `PROCESSOR_DB_DSN` → `fleet_writer` |
| Grafana datasource | `deploy/k8s/base/grafana.yaml:78`, `deploy/grafana/**` | → `grafana_ro` |
| postgres_exporter | `deploy/k8s/base/timescaledb.yaml:112-125` | → `fleet_exporter` (loopback, no password needed) |
| fleet-api | `deploy/k8s/base/fleet-api.yaml:81-82`, `docker-compose.yml:178` | out of A-127's scope; §5.3's RLS hazard, owned elsewhere |

Concretely, Wave 2 must:

1. Add password keys for the three roles to `deploy/k8s/overlays/*/secret.env{,.example}` and
   `.env.example` — except `fleet_exporter` if it stays on loopback.
2. Set the passwords. The migration cannot carry them without committing a secret, so this
   belongs in `db/migrate.sh` as a post-migration step running
   `ALTER ROLE <role> PASSWORD` from the environment — the migrate Job already holds superuser
   credentials and this keeps "one migration path, not two". **It must use psql's quoted
   interpolation (`-v pw="$…"` / `:'pw'`), not shell interpolation into a SQL literal**, or it
   reproduces A-123 on a password.
3. Repoint the four DSNs in the table above.
4. Verify with the matrix above: `fleet_writer` completes a pass and is refused `TRUNCATE`.
5. Know that `fleet_writer` has **no privileges on tables created by future migrations**. Either
   add `ALTER DEFAULT PRIVILEGES FOR ROLE fleet IN SCHEMA public GRANT …`, or make "grant to
   `fleet_writer`" part of the checklist for every new migration. As it stands, a 005 that adds a
   table the processor writes will fail at runtime with `permission denied` and nothing will have
   warned.
6. If the per-vehicle watermark lands (CR-2), `fleet_writer` needs `INSERT` on `rollup_state`,
   which 004 currently withholds by design.

---

## Tests

`test_processor_ack.py` (25 tests) and `test_rollup_statements.py` (19 + 1 skip) **execute** and
are good. They cover the CRITICAL's decision logic with no database and no driver, which is the
right trade for a CI that installs only `fc_common` + pytest. `processor_stubs.py` is careful:
the stubs are installed for the import only and removed from `sys.modules` in a `finally`, and
`conftest.import_service` already clears the `app` namespace per service, so neither ingest-api
nor vehicle-sim can inherit a fake `nats`. I checked the whole suite for leakage — 300 passed, no
ordering sensitivity.

### `test_rollup_statements.py` would genuinely have caught P-5 — claim verified

The rule is "a statement may only reach past `MAX_FIXED_SCAN_MINUTES` (5) if it drives its lower
bound from `rollup_state`, in which case the ceiling is `MAX_SCAN_HOURS` (12)". `_CLOCK_BOUND`
matches `now() - INTERVAL 'x'` and deliberately does not match `col - INTERVAL 'x'` (the
row-correlated trip-gap probe), which is the right distinction.
`test_the_rule_would_have_rejected_the_statement_p5_was_filed_against` feeds the pre-fix
`now() - INTERVAL '6 hours'` text, which contains no `rollup_state`, so the ceiling is 5 minutes
and 6 hours is rejected. **The claim holds: this file, at review time, with no database, would
have failed on the statement P-5 was filed against.** It is the cheapest test in the wave and the
highest-value one.

Two limits worth recording. `widest_allowed()` keys on the substring `"rollup_state"` anywhere in
the SQL, so a future statement could buy the 12 h allowance with a comment (harmless today, since
the statements are built without SQL comments). More importantly the rule measures *declared
window width*, not cost — the shipped TRIPS passes it and still cannot run in 30 s (A-105). A
companion assertion tying `MAX_SCAN_HOURS` to `STATEMENT_TIMEOUT` through a measured per-minute
cost would close that, and is what CR-4 asks for.

### `test_rollup_sql.py` always skipping is **not** acceptable as shipped

`pytest.importorskip("psycopg")` at module scope means the file contributes exactly **one**
skip and none of its ~17 test functions ever run:

```
SKIPPED [1] tests\unit\test_rollup_sql.py:33: no driver; see module docstring
```

Skipping by default is a reasonable choice — the 62-test baseline must not acquire a Docker
dependency, and `requirements-dev.txt` now exists as the opt-in. What is not acceptable is that
nothing executes it anywhere, because the file is **not merely unexecuted, it is unexecutable as
written**, and the always-skip is what hides that. Two concrete defects, CR-5 and the A-104
coverage gap below:

- **CR-5.** `test_weak_battery_stays_open_while_the_fault_persists` (lines 276-288) would
  **fail**. Its `seed()` helper (line 71) runs one autocommitted `INSERT` per metric, so `now()`
  — which is `transaction_timestamp()` — differs between the `module_voltage` seed and the `rpm`
  seed, and `CLOSE_STALE`'s `e.ts = r.ts` equality then matches nothing. Measured above: 462
  rows, 462 distinct timestamps, **0 exact matches**, and the alert is closed when the test
  asserts it stays open. `test_weak_charging_*`-shaped tests will have the same problem. The fix
  is one line — seed all metrics for a scenario in a single statement, or stamp from one
  captured timestamp — and the test then genuinely guards A-107 *and* A-109.
- **A-104 coverage.** `test_window_edge_does_not_manufacture_partial_trips` seeds a trip 30
  minutes old against a 6-hour watermark, so the window edge never crosses the trip's start —
  which means the **pre-fix statement would pass it too** (with the trip entirely inside the
  window, `lag(ts) IS NULL` lands on the true first sample). My S2 run above shows what it takes
  to exercise the defect: the edge must advance past the start, which is why A-104's verify
  specified "a 20-minute trip starting 6 h 10 min ago". The executing structural guard
  (`test_trips_is_watermark_driven_not_fixed_window`, which asserts `"lag(ts)" not in trips`) is
  what actually protects A-104 today — and note that CR-3 reintroduces `lag(`, so that assertion
  must be rewritten to assert the *edge-only* probe rather than the absence of `lag`.

Given F2's report says "every assertion here was also verified by hand", CR-5 is direct evidence
that at least one was not. That is the cost of a file that cannot be run in CI.

---

## CHANGES REQUESTED — the concrete list

- **CR-1** (A-104) — Declared behaviour change 2 is wrong: a >12 h drive captured while young is
  recorded **truncated and frozen** (`ended_at` 12 h stale, `distance_km` frozen), not "never
  recorded"; only a never-captured drive yields 0 rows. Correct the statement, and either record
  the drop or accept it explicitly. Verified: `rows 1, ended_at_hours_ago 12.0`.
- **CR-2** (A-104) — `greatest(…, now() - MAX_SCAN)` in `ADVANCE_TRIPS_WATERMARK` drags the
  watermark *forward* past real data, so an idle or long-idle fleet scans a permanent 12 h window
  — 2× the 6 h A-105 was filed against (verified: `wm_age_hours 12.00`) — and a long drive can
  never return to view. I concur with B2 and with the per-vehicle watermark decision; amend
  `rollup_state` in place to `(name, vehicle_id, …)` while 004 is uncommitted, and add `INSERT`
  on `rollup_state` to `fleet_writer`.
- **CR-3** (A-105) — **Blocking.** TRIPS takes **15.8 s** per pass at 50 cars × 1 Hz × 1 h, and
  at the 6 h watermark 004 itself seeds it exceeds `statement_timeout = 30s`; the abort rolls
  back `close_stale`'s successful `UPDATE 1` *and* the watermark advance, so the rollup outage is
  permanent and self-sustaining (real output above). Fix: keep `lag()` for every row and fire the
  correlated probe only where `lag(ts) IS NULL`. Verified identical output at **19–27× the
  speed** (5,830 → 308 ms; 11,080 → 414 ms). Root causes: `is_start` evaluated twice per row
  (SubPlan 1 + SubPlan 2, 96% of runtime), the probe unable to put `vehicle_id` in the Index Cond
  on `readings_metric_ts`, and the watermark bound degraded to a Join Filter.
- **CR-4** (A-105) — Make `MAX_SCAN_HOURS`, the `rollup_state` seed and `STATEMENT_TIMEOUT`
  mutually consistent and show the arithmetic; and move `trips_watermark` out of the transaction
  a TRIPS failure aborts (or split per A-110), since as shipped the one statement that could let
  the system recover is guaranteed to be rolled back by the failure it must recover from.
- **CR-5** (tests) — `test_rollup_sql.py::test_weak_battery_stays_open_while_the_fault_persists`
  would fail: its two `seed()` calls commit separately so `now()` differs and `e.ts = r.ts`
  matches nothing (verified: 462 rows, 462 distinct ts, 0 matches). Seed a scenario's metrics in
  one statement. Also rework `test_window_edge_does_not_manufacture_partial_trips`, which the
  pre-fix statement would also pass, and rewrite
  `test_trips_is_watermark_driven_not_fixed_window`'s `"lag(ts)" not in trips` assertion, which
  CR-3 invalidates.
- **CR-6** (docs) — `docs/TECHNICAL_PLAN.md:326` still reads `max_deliver 5`. It is the
  authoritative design doc and §6.2 is the section this fix implements.
- **CR-7** (A-127) — Correct `004:252-259`: NULL-password LOGIN roles *can* authenticate over
  loopback and the local socket, because the image's `pg_hba.conf` has `trust` for both
  (verified). No new privilege, but the claim as written is wrong — and the corollary is that
  `fleet_exporter` can be wired up over loopback with no Secret at all.

## Noted, not required

A-101's post-budget silence (no `MAX_DELIVERIES` advisory consumer) — outside my own fix's scope.
A-101's `23503`-during-migration window between 001 and 002 committing. `fleet_prune_history`
ignoring its `config JSONB`. A-103's escalation overwriting the warn's `detail` and
double-counting one incident. A-109's severity should rise: the close side's skew failure is a
false all-clear, not a missed detection. A-111 only affects new chunks, so the first week after
004 is TRIPS' worst case. The `Dockerfile` change in this slice is A-125/A4's, correctly
attributed. A-110/A-112/A-114/A-115/A-116/A-117/A-118/A-119/A-120/A-121/A-122/A-123/A-124/A-126
remain open as declared.

## Reproduction

```
docker run -d --rm --name <tmp> -e POSTGRES_PASSWORD=<x> -e POSTGRES_USER=fleet \
    -e POSTGRES_DB=fleet -p 15433:5432 timescale/timescaledb:2.17.2-pg16
docker cp db/migrations <tmp>:/migrations && docker cp db/migrate.sh <tmp>:/migrate.sh
docker exec -e POSTGRES_USER=fleet -e POSTGRES_PASSWORD=<x> -e POSTGRES_DB=fleet \
    -e PGHOST=localhost <tmp> sh /migrate.sh
```

Statement text was extracted from the shipped modules via `tests/unit/processor_stubs.py`
(`import_processor("app.main")` / `("app.rollup")`) rather than retyped, so every result above is
against the code as committed. Container removed after the run; local Docker state otherwise
untouched.

---

# Round 2 — re-review of F2's consolidated pass

Suite reproduced: **386 passed, 5 skipped, 0 failed**. A2 slice: **49 passed, 2 skipped**.
All measurements below in a fresh throwaway `timescale/timescaledb:2.17.2-pg16`
(`docker run --rm`, port 15434, no volumes, removed afterwards; the 12 stopped Compose
containers untouched). Statement text extracted from the shipped modules via
`processor_stubs.import_processor`, not retyped.

## Round-2 verdict table

| Finding | Round 2 |
|---|---|
| **A-104** (round 2 of 3) | **APPROVE** |
| **A-105** (round 2 of 3) | **APPROVE** |
| **A-109** (round 1) | **APPROVE — close, with the resting rule split out** |
| **A-112** (round 1) | **APPROVE** |
| A-101 / A-102 / A-103 / A-106 / A-107 / A-108 / A-111 / A-127 | re-confirmed, no regression |

**Nothing is still CHANGES REQUESTED.** Four non-blocking notes at the end, one of which
(the per-statement advisory lock) is new in round 2 and should be routed rather than fixed here.

## CR-3 — closed. 2,041 ms at real density, and F2's *explanation* is wrong

Measured on one seed, both variants, identical data: 50 cars x 1 Hz x **3 h**, 25-minute drives
separated by 5-minute parks, so six real sessions per vehicle — 1,620,000 rows, 450,000 of them
`rpm > 400`, 446,700 in the scan window.

```
##### how many rows hit the prev_ts IS NULL branch?
 window_rows | prev_ts_null_rows | vehicles
      446700 |                50 |       50

##### SHIPPED round-2 TRIPS (lag + edge-only probe + MATERIALIZED)
INSERT 0 250     Time: 2040.939 ms (00:02.041)
 shipped_trips |          first_start          |   km
           250 | 2026-11-19 17:03:17.029722+00 | 6250.00

##### ROUND-1 TRIPS (probe on every row) on identical data
INSERT 0 250     Time: 21532.395 ms (00:21.532)
 round1_trips  |          first_start          |   km
           250 | 2026-11-19 17:03:17.029722+00 | 6250.00
```

**10.6x, byte-identical output** — same 250 trips, same `first_start`, same 6250.00 km.

**2,041 ms is the headroom I want.** It is 6.8% of the 30 s `statement_timeout` (**14.7x
headroom**) and 3.4% of the 60 s period, and this is the *cold* case — the first pass with no
watermarks. It also independently confirms F2's arithmetic: 0.6 s/h x 3 h ~= 1.9 s predicted,
2.04 s measured. For contrast the round-1 statement on the same data sits at **21.5 s, 72% of the
timeout** — one longer drive from the self-sustaining outage.

**F2's explanation for 5.9x rather than my 19-27x does not hold.** The claim is that its seed is
one continuous trip per vehicle, "so both versions have only 50 `prev_ts IS NULL` rows". The
second half is true but it is not a property of the seed: `lag(ts) OVER (PARTITION BY vehicle_id
ORDER BY ts)` is NULL exactly once per partition, so the new statement fires **exactly one probe
per vehicle for any trip shape whatsoever**. My seed has six sessions per vehicle and 250 trips
and still reports `prev_ts_null_rows = 50`. Trip shape cannot enter the new version's probe count.

The ratio is set by the *old* version's cost, which is `2 x window_rows` probes (the double
SubPlan) times the per-probe cost, divided by the new version's total — and the new version still
pays the sort, window and aggregate over 446,700 rows plus the `measured` join for 250 trips,
which is real work the old version also paid. So the ratio compresses as the window grows and as
more trips are produced, and it widens when the probe dominates. That is why I saw 19-27x on
sparser windows and 10.6x here. **The measurement is credible; the stated reason is not, and the
reason matters** — as written it implies the fix is shape-sensitive, when in fact it is
unconditionally 50 probes. Worth correcting in the comment at `rollup.py:226-231`, which is
otherwise accurate.

## CR-2 and CR-4 — both closed

**The forward drag is gone.** Idle fleet, one trip 9 h old, watermark 10 h old:

```
 wm_age_hours_BEFORE | 10.00
INSERT 0 0
 wm_age_hours_AFTER  | 10.00
```

Round 1 pulled this to my measured `12.00`. The `greatest(..., now() - MAX_SCAN)` clamp is out of
the stored value and the floor now lives in the scan as a literal
(`r.ts > now() - INTERVAL '3 hours'`), which is also what keeps it available for chunk exclusion.
A vehicle whose trips are all older than `MAX_SCAN_HOURS` simply keeps its stale watermark and the
scan floor bounds the work — correct, and the `ADVANCE` statement's own
`WHERE t.ended_at > now() - 3 hours` is what makes that explicit.

**`MAX_SCAN_HOURS` 12 -> 3 is justified by my own figure**, and `MAX_SCAN_HOURS` being the only
constant left is the right structural answer to CR-4: 004 no longer seeds a competing watermark,
so the three numbers that disagreed are now one. `test_the_scan_horizon_leaves_room_inside_the_statement_timeout`
encodes the relation (`MAX_SCAN_HOURS x 0.6 s/h < timeout / 4` and
`< INTERVAL_SECONDS / 4`) and is the right invariant — it makes raising the horizon fail a test
rather than fail in production.

**The per-vehicle watermark works, and narrows the steady state 15x.** After one advance:

```
 wm_rows | oldest_min | newest_min
      50 |          7 |          7
-- steady-state window after the watermark exists (was 446,700 rows cold)
 steady_state_window_rows | 30000
-- pass 2 of TRIPS, steady state
INSERT 0 0   Time: 168.818 ms
 trips_after_pass2 |   km
               250 | 6250.00
```

50 rows, one per vehicle, each pinned at its own in-progress session's start. The window falls
**446,700 -> 30,000 rows** and the pass falls **2,041 ms -> 169 ms**, while remaining idempotent —
0 new rows, the same 250 trips and the same 6250.00 km. The `LEFT JOIN` against a <=50-row table
is the right call over a correlated lookup.

**The self-sustaining outage is genuinely broken.** Forcing TRIPS to time out in its own
transaction, with the surrounding statements in theirs:

```
-- statement 3 (close_stale), own transaction
UPDATE 1
-- statement 5 (trips), own transaction, forced to time out
ERROR:  canceling statement due to statement timeout
ROLLBACK
-- statement 6 (trips_watermark), own transaction, runs anyway
   kind   | close_survived_the_trips_timeout
 overheat | t
```

In round 1 that last value was `f`. `close_stale`'s successful `UPDATE` now survives, the
watermark advance still runs, and `ExceptionGroup` carries every failure to `run()` rather than
the first one masking the rest. This is the half of A-110 CR-4 required — confirmed.

## A-109 — APPROVE, and my ruling: it can close without the resting rule

At 120 ms skew between `module_voltage` and `rpm`, which is what a sequential PID reader produces:

```
 exact_ts_matches | paired_within_tolerance
                0 |                      60
-- new WEAK_CHARGING (LATERAL tolerance join), expect one CRITICAL alert
     kind     | severity |       detail
 weak_battery | critical | {"min_volts": 12.4}
-- new CLOSE_STALE: the fault is live, it must stay open
UPDATE 0        |  NEW close | still_open     | t
-- OLD CLOSE_STALE (e.ts = r.ts) on the same live fault
UPDATE 1        |  OLD close | falsely_closed | t
```

Zero exact matches, 60 paired within tolerance. The open side fires where the equality join found
nothing, the severity is `critical` per section 6.3, and — the point I raised in round 1 — **the
old close statement falsely closed a live fault and the new one does not**. One
`RPM_MATCH_TOLERANCE` shared by both rules is the right shape: the two must not drift, because
looser-on-close is A-107 and tighter-on-close is the false all-clear.

**Ruling: A-109 closes here. The resting-voltage warn rule splits out as a successor finding, not
a reopening of A-109.** My reasoning, since I filed the finding: A-109's defect is the one in its
title — the exact-timestamp join and the wrong severity — and both are fixed and verified. The
resting rule (`< 12.2 V with rpm = 0`) is a section 6.3 rule that was *never implemented*;
implementing it is additive scope, a fifth alert statement, not a correction to code under review.
F2's characterisation is right.

Two conditions on the split, because the successor finding must carry them or they will be lost:

1. `alerts.py:29` is unchanged and still reads `value < BATTERY_WEAK_RESTING_V - 1.0` — an 11.2 V
   floor derived by arithmetic from a constant named for 12.2 V, which the sim's own
   `weak_battery` fault (11.4 V) never reaches. `BATTERY_WEAK_RESTING_V` is therefore still
   effectively dead at its stated value. That belongs in the same successor finding.
2. With `WEAK_CHARGING` now opening `critical` and `alerts.py:29` also opening `critical`, **no
   statement anywhere opens a `weak_battery` warn**, so the escalation guard on `WEAK_CHARGING`'s
   `ON CONFLICT` is currently unreachable. Harmless, and it becomes live the moment the resting
   warn rule lands — which is an argument for landing it, not against the split.

Section 11's P4 exit criterion ("every alert kind fires on an injected fault") still holds without
it: the sim's `weak_battery` fault drives, so `rpm > 500` and the charging rule fires.

## A-112 — APPROVE

`_extend_ack_deadlines` is triggered on wall clock (`ack_wait_seconds / 2`), not message count,
and refreshes `msgs[index:]` — so it costs nothing on a fast loop and only pays round trips when
the loop is genuinely slow, which is the correct shape and better than the "every N messages" my
finding proposed. The DTC loop is one `executemany` guarded by `if batch.dtcs`. `_dedupe_alerts`
is right on both tie-breaks I care about: `rank > current_rank or (rank == current_rank and
ts < current[3])` keeps the most severe so `OPEN_ALERT` still sees the critical that escalates an
open warn, and the earliest among equals so `opened_at` still marks onset. Leaving `fetch_batch`
at 100 is defensible now that the keepalive exists — the sizing constraint in my finding was a
workaround for the missing `in_progress()`, and the latency argument at 3 cars is real.

## Re-confirmed, no regression

004 still applies cleanly and is still re-runnable both through `migrate.sh`'s filename guard and
directly past it (`EXIT=0`, still 7 jobs at `job_id >= 1000`, no duplicates). `rollup_state` is
`(name, vehicle_id, watermark, updated_at)` PK `(name, vehicle_id)` with the FK to
`vehicles ON DELETE CASCADE`, and **not seeded** — 0 rows after migration, which removes the
constant that made the first pass ~100 s in round 1.

The `GRANT SELECT, INSERT, UPDATE ON rollup_state TO fleet_writer` I flagged as missing is
present and sufficient, and the privilege boundary still holds:

```
INSERT 0 50
 watermark_rows_written_by_fleet_writer | 50
 extract | 1800.010765            -- WATERMARK_AGE_QUERY, as fleet_writer
ERROR:  permission denied for table readings   -- TRUNCATE readings
ERROR:  permission denied for table readings   -- DELETE FROM readings
```

`ACK_PENDING` (`processor_consumer_ack_pending` from `info.num_ack_pending`) and `WATERMARK_AGE`
(`processor_rollup_watermark_age_seconds` from `min(watermark)`) are both exported;
`_publish_watermark_age` is outside the statement loop and its failure is collected into the
`ExceptionGroup` rather than swallowed. `db_pool_max: 4 -> 2` is consistent with 6 short checkouts
per pass and one per batch. CR-6 is fixed at `TECHNICAL_PLAN.md:326` (`max_deliver 1000`) and
:327 (DLQ immediately on a poison payload). CR-7 is corrected with `pg_hba.conf` quoted verbatim
and the `fleet_exporter`-needs-no-Secret corollary spelled out.

## CR-1's corrected statement — accurate, and the trade is right

The round-2 text (recorded truncated then frozen, `ended_at` up to 3 h stale, `distance_km`
frozen at its horizon-time value, `distance_today_km` **under**-counts, 0 rows only for a drive
never seen while young) matches exactly what I measured in round 1 and is now correct. Assigning
the residual to A-117 is right — A-117 already owns "`ended_at` is never NULL", and the fix there
(leave `ended_at` NULL while the session may still grow) is what makes a frozen row
self-describing. **The trade is the right one**: 12 h -> 3 h does make the truncation reachable
sooner, but it buys a 4x narrower steady-state scan, and I measured the per-vehicle watermark
pulling the real steady state down to 30,000 rows / 169 ms regardless. A >3 h unbroken drive is
outside the sim's drive cycle entirely, and for a real fleet an `ended_at` that stops advancing is
a visible symptom, where round 1's alternative — a 12 h fleet-wide scan that times out and takes
all alerting with it — was not.

## CR-5's test defects — fixed, and the shape assertion is the right invariant

`seed()` now writes a whole scenario in one statement over one `generate_series` with
`CROSS JOIN unnest(names, values)`, so every metric at tick *n* shares a timestamp, and the
docstring records the 462-rows/462-distinct-timestamps measurement that motivated it. The
weak-battery test asserts `paired > 0` ("the scenario did not pair its metrics, so it proves
nothing"), so it cannot silently invert again. The A-104 edge test now tracks `crossed` and
asserts the scan edge actually advanced past `started_at`, so it cannot pass vacuously — and its
comment correctly notes that round 1's `greatest(...)` clamp was itself what hid the defect by
pinning the edge at the horizon.

**The shape assertion is the right invariant.** It asserts four things — `lag()` present in its
exact partitioned form, the probe positioned under a `WHEN prev_ts IS NOT NULL` branch by index
order, `lag(ts) ... IS NULL` never a start condition on its own, and `MATERIALIZED` present — and
each one maps to a specific way the fix can regress. F2's reasoning for not asserting the absence
of `lag(` is correct and is the key point: that assertion was mine from round 1, and CR-3
invalidated it, because the fix *is* the reintroduction of `lag()`. Asserting the probe alone
would have permitted it back onto every row, which is the 21.5 s statement. Pinning position
rather than presence is what distinguishes the fix from both failure modes. Asserting
`MATERIALIZED` is the one I would have missed: without it the planner can re-inline `gaps` and
silently restore the double evaluation, and nothing else in the suite would notice.

`test_rollup_sql.py` still skips in CI by design (1 skip, `requirements-dev.txt` is the opt-in).
That is now acceptable: the three defects that made it *unexecutable* are gone, each premise
self-asserts, and the executing `test_rollup_statements.py` carries the structural guards.

## Non-blocking notes

1. **New in round 2 — the advisory lock is now per statement, not per pass.** `_run_statement`
   takes `pg_try_advisory_xact_lock` in each of six transactions, so two replicas can interleave
   statements of "the same pass", and a replica that loses the lock mid-pass returns `ran_any`
   and reports `PASSES{outcome="ok"}` having run only a prefix. Not a correctness problem — every
   statement is independently idempotent, all replicas iterate in the same order, and the module
   docstring already says a lock failure is harmless — but `PASSES{outcome="ok"}` now means "ran
   at least one statement", which is weaker than the dashboard implies. **A-121's
   `processor_rollup_last_success_seconds` gauge is the right fix and is still open**; route this
   there rather than re-plumbing the lock.
2. **A-110 disposition.** The one-transaction-per-statement restructure closes all three of
   A-110's structural problems: alert latency no longer equals pass duration, a TRIPS failure no
   longer rolls back earlier statements (verified above), and the multi-minute snapshot that
   pinned autovacuum's horizon on `readings` is gone. **Keep A-110 open only for the
   `processor_rollup_statement_seconds{name}` histogram and the `lock_timeout = '5s'` it also
   asked for, and downgrade it to LOW.** The `name` loop variable is now used (`add_note`) but
   still not timed, so per-statement cost remains unobservable — which is exactly the number that
   would have made this round's 15.8 s visible without an `EXPLAIN`.
3. `_extend_ack_deadlines` does `except Exception: return`, so one message's failed
   `in_progress()` abandons the refresh for every message after it. `continue` is the safer verb;
   the consequence of the current form is the old behaviour (redelivery) for the tail, which is
   why it is a note and not a change.
4. `TECHNICAL_PLAN.md:324` still reads `discard old` for the TELEMETRY stream, which F1's
   `DiscardPolicy.NEW` contradicts. Same code block as the CR-6 lines just corrected. **A1/F1's
   slice, not F2's** — routing it rather than claiming it.
