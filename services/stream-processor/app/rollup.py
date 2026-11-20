"""Windowed derivations: trips and sustained-condition alerts.

These run as SQL on a ticker rather than as streaming state, because the
processor may be running in up to six replicas sharing one consumer with no
per-vehicle ordering (docs/TECHNICAL_PLAN.md §6.3). A Postgres advisory lock
elects one replica to run each pass; the statements are idempotent anyway, so a
lock failure is harmless rather than dangerous.

Every statement here bounds its scan of `readings`. The short-window alert
rules bound it with a literal interval; TRIPS cannot (a trip is open-ended) and
so drives its lower bound from the `rollup_state` watermark instead. A fixed
multi-hour window rescanned every 60 s is the defect A-105/P-5 describes, and
tests/unit/test_rollup_statements.py enforces the rule statically.

Each statement runs in its own transaction (see `run_once`). That is the half
of A-110 that A-105's `statement_timeout` made mandatory: with all six in one
transaction a TRIPS overrun rolled back the alert statements that had already
succeeded *and* the watermark advance, so the next pass repeated identically
and the outage sustained itself.
"""

import asyncio

from prometheus_client import Counter, Gauge
from psycopg_pool import AsyncConnectionPool

from fc_common.logging import setup

log = setup("rollup")

PASSES = Counter("processor_rollup_passes_total", "Rollup passes", ["outcome"])

# B2 6b. The read-path cost of TRIPS is a function of how far back the
# watermark sits, and nothing observed it. This is the realised scan width —
# graph it rather than EXPLAINing the statement.
WATERMARK_AGE = Gauge(
    "processor_rollup_watermark_age_seconds",
    "Age of the oldest trips watermark: the widest window TRIPS will scan",
)

INTERVAL_SECONDS = 60
LOCK_KEY = 0x11E7C0  # arbitrary, just has to be stable across replicas

# A-105. A pass that cannot finish inside its own period is worse than a failed
# one: passes serialise behind `await run_once`, so the effective period becomes
# duration + 60 s and trips simply go stale with nothing in the log. Fail loudly
# instead. Applied as SET LOCAL via set_config(..., is_local => true).
STATEMENT_TIMEOUT = "30s"

# A-104/A-105/CR-4. The single constant that bounds how far back TRIPS reads.
#
# The arithmetic, so the next change cannot break it silently. A2 measured the
# statement below (lag + edge-only probe) at ~3.7 s extrapolated to a real 6 h
# of 50-car 1 Hz data, i.e. **~0.6 s per hour of window** at the project's
# target scale. Therefore:
#
#     3 h window  x  0.6 s/h   ~=  1.9 s per pass
#     against STATEMENT_TIMEOUT 30 s  -> ~16x headroom
#     against INTERVAL_SECONDS 60 s   -> ~3% of the period
#
# There used to be three constants that had to agree — this one, a separate
# `now() - INTERVAL '6 hours'` seed in migration 004, and the timeout — and
# they did not: the 6 h seed alone measured ~100 s against a 30 s timeout on
# first deployment. 004 no longer seeds a watermark at all; a vehicle with no
# row simply scans from this floor, so there is one number, not three.
#
# Raising this is a performance decision, not a correctness one: multiply by
# 0.6 s/h and keep the result well under STATEMENT_TIMEOUT.
MAX_SCAN_HOURS = 3

# How far back of the watermark to re-read. Must exceed the trip-gap threshold
# so the sample that proves a session is still running stays in view.
WATERMARK_SLACK = "10 minutes"

# No statement may bound a `readings` scan with a fixed window wider than this.
# Anything needing more history drives its lower bound from `rollup_state`.
MAX_FIXED_SCAN_MINUTES = 5

# §6.3: sessions are separated by >=180 s of engine-off. (A-117 owns the
# off-by-one in the comparison itself.)
TRIP_GAP = "180 seconds"

# A-109. How far from a `module_voltage` sample to look for the `rpm` sample
# that says whether the engine was running. One constant because the rule that
# opens the alert and the rule that closes it must use the same tolerance —
# if the close side is looser than the open side the alert never closes
# (A-107), and if it is tighter it closes on a live fault.
RPM_MATCH_TOLERANCE = "2 seconds"

# Interpolated, not bound: these are module constants, never input. SQL cannot
# parameterise an interval literal inside a window frame or a CTE.
_MAX_SCAN = f"INTERVAL '{MAX_SCAN_HOURS} hours'"

# --- sustained overheat: >110 C for at least 30 s in the recent window -------
SUSTAINED_OVERHEAT = """
    INSERT INTO alerts (vehicle_id, kind, severity, opened_at, detail)
    SELECT vehicle_id, 'overheat', 'warn', min(ts),
           jsonb_build_object('peak_c', max(value), 'samples', count(*))
    FROM readings
    WHERE metric = 'coolant_temp'
      AND value > 110
      AND ts > now() - INTERVAL '2 minutes'
    GROUP BY vehicle_id
    HAVING max(ts) - min(ts) >= INTERVAL '30 seconds'
    ON CONFLICT (vehicle_id, kind) WHERE closed_at IS NULL DO NOTHING
"""

# --- charging-system fault: engine running but bus voltage low ---------------
# A-109. The join used to be `e.ts = r.ts`, which is sound only because
# vehicle-sim computes one `datetime.now()` per tick and stamps all ten metrics
# with it. A real ELM327/socketCAN reader polls PIDs sequentially at ~50-100 ms
# each, so rpm and module_voltage would never share a microsecond-precision
# TIMESTAMPTZ and this rule would silently stop existing — on a reader swap the
# plan (§5.1) presents as "a swap of the reader, not a rewrite".
#
# Severity is 'critical', not 'warn': §6.3 defines `module_voltage < 13.0 V with
# rpm > 500` as critical. The matching resting-voltage *warn* rule (`< 12.2 V
# with rpm = 0`) is still unimplemented — see the write-up.
WEAK_CHARGING = f"""
    WITH running AS (
        SELECT r.vehicle_id, r.ts, r.value AS volts
        FROM readings r
        JOIN LATERAL (
            SELECT e.value
            FROM readings e
            WHERE e.vehicle_id = r.vehicle_id
              AND e.metric = 'rpm'
              AND e.ts <= r.ts
              AND e.ts >  r.ts - INTERVAL '{RPM_MATCH_TOLERANCE}'
            ORDER BY e.ts DESC
            LIMIT 1
        ) engine ON TRUE
        WHERE r.metric = 'module_voltage'
          AND r.ts > now() - INTERVAL '2 minutes'
          AND engine.value > 500
    )
    INSERT INTO alerts (vehicle_id, kind, severity, opened_at, detail)
    SELECT vehicle_id, 'weak_battery', 'critical', min(ts),
           jsonb_build_object('min_volts', min(volts))
    FROM running
    WHERE volts < 13.0
    GROUP BY vehicle_id
    HAVING count(*) >= 10
    ON CONFLICT (vehicle_id, kind) WHERE closed_at IS NULL DO UPDATE
        SET severity = EXCLUDED.severity,
            detail   = EXCLUDED.detail
      WHERE alerts.severity   = 'warn'
        AND EXCLUDED.severity = 'critical'
"""

# --- auto-close: condition absent for 5 minutes ------------------------------
# A-107. The `weak_battery` branch carries the same engine-running qualifier as
# WEAK_CHARGING above. Without it the close condition is strictly weaker than
# the open condition, and since a healthy resting battery reads 12.6 V — which
# is `< 13.0` — the NOT EXISTS always found a match and the alert never closed.
# `alerts_one_open` then meant that vehicle could never raise another
# `weak_battery` alert for the life of the database.
#
# A-109, close side. This is the more dangerous half and A-109's write-up does
# not say so: with per-metric timestamp skew the inner EXISTS matches nothing,
# NOT EXISTS is satisfied, and this statement closes a weak_battery alert
# **while the charging fault is live** — a false all-clear on the operator's
# inbox, not a missed detection. Both sides now use RPM_MATCH_TOLERANCE.
CLOSE_STALE = f"""
    UPDATE alerts a SET closed_at = now()
    WHERE a.closed_at IS NULL
      AND a.kind IN ('overheat', 'weak_battery', 'overrev')
      AND NOT EXISTS (
          SELECT 1 FROM readings r
          WHERE r.vehicle_id = a.vehicle_id
            AND r.ts > now() - INTERVAL '5 minutes'
            AND (
                 (a.kind = 'overheat'     AND r.metric = 'coolant_temp'   AND r.value > 110)
              OR (a.kind = 'weak_battery' AND r.metric = 'module_voltage' AND r.value < 13.0
                  AND EXISTS (
                      SELECT 1 FROM readings e
                      WHERE e.vehicle_id = r.vehicle_id
                        AND e.metric = 'rpm'
                        AND e.ts <= r.ts
                        AND e.ts >  r.ts - INTERVAL '{RPM_MATCH_TOLERANCE}'
                        AND e.value > 500
                  ))
              OR (a.kind = 'overrev'      AND r.metric = 'rpm'            AND r.value > 6000)
            )
      )
"""

# --- DTC episodes: close one when the lamp has been out for 5 minutes --------
# A-108. `dtc_events` now holds one row per open episode, keyed by the partial
# unique index `dtc_events_open (vehicle_id, code) WHERE cleared_at IS NULL`
# that 004 creates. Nothing ever set `cleared_at`, so without this statement
# that index would pin the first code a vehicle ever threw open forever.
CLEAR_STALE_DTC = """
    UPDATE dtc_events d SET cleared_at = now()
    WHERE d.cleared_at IS NULL
      AND NOT EXISTS (
          SELECT 1 FROM readings r
          WHERE r.vehicle_id = d.vehicle_id
            AND r.metric = 'mil_on'
            AND r.value >= 1
            AND r.ts > now() - INTERVAL '5 minutes'
      )
"""

# --- trips: sessions separated by >=180 s of engine-off -----------------------
# Sessions are found with a gap-and-island scan over the rpm series, then speed
# is integrated over the 1 Hz samples for distance. UNIQUE (vehicle_id,
# started_at) makes re-running this a no-op.
#
# A-104 — a session start is a property of the data, never of the scan window:
#
#   * `is_start` was `ts - lag(ts) > 180s OR lag(ts) IS NULL`. The second branch
#     made the *window edge* a start: once the edge passed a trip's true first
#     sample, `min(ts)` became "first rpm>400 sample after the edge" and
#     advanced every pass, so `ON CONFLICT (vehicle_id, started_at)` never
#     matched and each pass inserted a new, shorter trip — about 19 phantom
#     rows for a 20-minute trip, which `distance_today_km` then summed.
#   * The `IS NULL` branch is now where a correlated NOT EXISTS probe asks the
#     data directly: is there an rpm>400 sample in the preceding 180 s? If so
#     this row is a continuation that the window merely cut, not a start.
#   * `bool_or(is_start = 1)` in `bounds` drops a session the scan caught only
#     the tail of, so a cut session is not inserted truncated. It reappears
#     whole on a later pass, because the watermark cannot advance past an
#     in-progress trip's own start.
#
# A-105/CR-3 — the probe fires only where `lag(ts) IS NULL`, which is **exactly
# once per vehicle per pass**: `lag()` is NULL once per window partition, so the
# probe count is the number of vehicles in the window and nothing else. It does
# not vary with how many trips those vehicles made. Probing every row instead
# cost 96% of the statement's runtime — `is_start` is referenced twice
# downstream, so Postgres inlined the CTE and evaluated the SubPlan twice per
# row — and put the pass at 15.8 s against a 30 s timeout.
#
# Measured at 50 cars x 1 Hz x 3 h (1.62 M rows, 446,700 in window), both
# variants on one seed: 21,532 ms -> 2,041 ms, byte-identical output. The ratio
# is set by the old version's 2 x window_rows probes against this version's
# sort/window/aggregate over the same rows, so it *grows* with window width
# rather than depending on trip shape — a narrower window shows a smaller
# multiple of a smaller number, not a different mechanism. Steady state after
# the per-vehicle watermark narrows the window is 30,000 rows and 169 ms.
#
# `MATERIALIZED` pins the single evaluation rather than relying on the planner.
#
# A-105 — `measured` filters `s.metric IN ('speed', 'coolant_temp')`. It
# aggregated only those two but joined all ten, discarding 80% of joined rows.
#
# CR-2 — the watermark is per vehicle. Fleet-wide, one car that never parks
# (`vehicle-sim/app/model.py:98` keeps an overheating car driving, which is
# exactly what `./fc.sh fault overheat` demonstrates) pinned the window open
# for the other 49. `rollup_state` is joined, not correlated per row, so it is
# one hash join against a table with one row per vehicle; the `now() - MAX_SCAN`
# floor stays a literal so chunk exclusion can still use it.
TRIPS = f"""
    WITH running AS (
        SELECT r.vehicle_id, r.ts
        FROM readings r
        LEFT JOIN rollup_state s
               ON s.name = 'trips' AND s.vehicle_id = r.vehicle_id
        WHERE r.metric = 'rpm'
          AND r.value > 400
          AND r.ts > now() - {_MAX_SCAN}
          AND (s.watermark IS NULL
               OR r.ts > s.watermark - INTERVAL '{WATERMARK_SLACK}')
    ),
    lagged AS (
        SELECT vehicle_id, ts,
               lag(ts) OVER (PARTITION BY vehicle_id ORDER BY ts) AS prev_ts
        FROM running
    ),
    gaps AS MATERIALIZED (
        SELECT vehicle_id, ts,
               CASE
                 WHEN prev_ts IS NOT NULL
                   THEN CASE WHEN ts - prev_ts > INTERVAL '{TRIP_GAP}' THEN 1 ELSE 0 END
                 WHEN EXISTS (
                     SELECT 1 FROM readings p
                     WHERE p.vehicle_id = lagged.vehicle_id
                       AND p.metric = 'rpm'
                       AND p.value > 400
                       AND p.ts <  lagged.ts
                       AND p.ts >= lagged.ts - INTERVAL '{TRIP_GAP}'
                 ) THEN 0
                 ELSE 1
               END AS is_start
        FROM lagged
    ),
    sessions AS (
        SELECT vehicle_id, ts, is_start,
               sum(is_start) OVER (PARTITION BY vehicle_id ORDER BY ts) AS session
        FROM gaps
    ),
    bounds AS (
        SELECT vehicle_id, session, min(ts) AS started_at, max(ts) AS ended_at
        FROM sessions GROUP BY vehicle_id, session
        HAVING bool_or(is_start = 1)
           AND max(ts) - min(ts) >= INTERVAL '60 seconds'
    ),
    measured AS (
        SELECT b.vehicle_id, b.started_at, b.ended_at,
               -- km/h sampled at 1 Hz: sum(v) / 3600 approximates distance in km
               coalesce(sum(s.value) FILTER (WHERE s.metric = 'speed'), 0) / 3600.0
                   AS distance_km,
               max(s.value) FILTER (WHERE s.metric = 'speed')        AS max_speed,
               max(s.value) FILTER (WHERE s.metric = 'coolant_temp') AS max_coolant
        FROM bounds b
        JOIN readings s
          ON s.vehicle_id = b.vehicle_id
         AND s.ts BETWEEN b.started_at AND b.ended_at
         AND s.metric IN ('speed', 'coolant_temp')
        GROUP BY b.vehicle_id, b.started_at, b.ended_at
    )
    INSERT INTO trips (vehicle_id, started_at, ended_at, distance_km, max_speed, max_coolant)
    SELECT vehicle_id, started_at, ended_at, distance_km, max_speed, max_coolant
    FROM measured
    ON CONFLICT (vehicle_id, started_at) DO UPDATE
        SET ended_at    = EXCLUDED.ended_at,
            distance_km = EXCLUDED.distance_km,
            max_speed   = EXCLUDED.max_speed,
            max_coolant = EXCLUDED.max_coolant
"""

# A-104/CR-2. Per vehicle, the watermark follows completed sessions and is
# pinned by an in-progress one. "In progress" is `ended_at` within the gap
# threshold — the gap is not yet confirmed, so the session may still grow and
# its first sample must stay inside the next scan.
#
# There is deliberately **no** `greatest(..., now() - MAX_SCAN)` here. That
# clamp dragged the watermark *forward* past real data, because `greatest`
# ignores NULLs in Postgres: any fleet whose newest completed trip was older
# than the clamp sat permanently at the clamp — a wider window than the fixed
# one A-105 was filed against — and a long drive could never come back into
# view. The floor belongs in the scan (TRIPS above), not in the stored value.
#
# `EXCLUDED.watermark > rollup_state.watermark` keeps it monotonic, so a pass
# that sees less data than its predecessor cannot rewind it.
ADVANCE_TRIPS_WATERMARK = f"""
    INSERT INTO rollup_state (name, vehicle_id, watermark, updated_at)
    SELECT 'trips', t.vehicle_id,
           coalesce(
             min(t.started_at) FILTER (WHERE t.ended_at > now() - INTERVAL '{TRIP_GAP}'),
             max(t.ended_at)
           ),
           now()
      FROM trips t
     WHERE t.ended_at > now() - {_MAX_SCAN}
     GROUP BY t.vehicle_id
    HAVING coalesce(
             min(t.started_at) FILTER (WHERE t.ended_at > now() - INTERVAL '{TRIP_GAP}'),
             max(t.ended_at)
           ) IS NOT NULL
    ON CONFLICT (name, vehicle_id) DO UPDATE
       SET watermark  = EXCLUDED.watermark,
           updated_at = now()
     WHERE EXCLUDED.watermark > rollup_state.watermark
"""

# Not in STATEMENTS: it returns a row rather than driving one.
WATERMARK_AGE_QUERY = """
    SELECT extract(epoch FROM now() - min(watermark))
      FROM rollup_state WHERE name = 'trips'
"""

STATEMENTS = (
    ("sustained_overheat", SUSTAINED_OVERHEAT),
    ("weak_charging", WEAK_CHARGING),
    ("close_stale", CLOSE_STALE),
    ("clear_stale_dtc", CLEAR_STALE_DTC),
    ("trips", TRIPS),
    ("trips_watermark", ADVANCE_TRIPS_WATERMARK),
)


async def _run_statement(pool: AsyncConnectionPool, name: str, sql: str) -> bool:
    """One statement in one transaction, under the advisory lock.

    Returns False if another replica holds the lock. Raises if the statement
    itself fails, with the statement's name attached.
    """
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            # A-102. Transaction-scoped, not session-scoped. A session lock plus
            # an unlock in `finally` meant any statement error left the unlock
            # running inside an aborted transaction: it raised
            # InFailedSqlTransaction, masked the real error, and — because
            # rollback does not release session advisory locks and the pool
            # returns connections without DISCARD ALL — left the lock held for
            # up to `max_lifetime`. An xact lock releases on commit *and* on
            # rollback, so there is nothing to undo.
            await cur.execute("SELECT pg_try_advisory_xact_lock(%s)", (LOCK_KEY,))
            row = await cur.fetchone()
            if not row or not row[0]:
                return False

            # SET LOCAL, spelled as a function so the value stays a bound
            # parameter. Scoped to this transaction, which is this statement.
            await cur.execute(
                "SELECT set_config('statement_timeout', %s, true)",
                (STATEMENT_TIMEOUT,),
            )
            try:
                await cur.execute(sql)
            except Exception as exc:
                # Which statement timed out or failed, in the log that run()
                # writes. Without this a statement_timeout is an anonymous
                # "rollup pass failed".
                exc.add_note(f"rollup statement {name!r} failed")
                raise
    return True


async def _publish_watermark_age(pool: AsyncConnectionPool) -> None:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(WATERMARK_AGE_QUERY)
            row = await cur.fetchone()
    if row and row[0] is not None:
        WATERMARK_AGE.set(float(row[0]))


async def run_once(pool: AsyncConnectionPool) -> bool:
    """One rollup pass. Returns False if another replica holds the lock.

    One transaction per statement, and a statement that fails does not stop the
    ones after it. Both properties are required rather than tidy: with all six
    in a single transaction, a TRIPS overrun against the `statement_timeout`
    that A-105 added rolled back `close_stale`'s successful UPDATE *and* the
    watermark advance — so the next pass scanned the identical window, failed
    identically, and the rollup outage sustained itself with no alert opening
    or closing. The watermark advance is specifically the statement that has to
    survive a TRIPS failure, because it is what lets the next pass do less work.
    """
    failures: list[Exception] = []
    ran_any = False

    for name, sql in STATEMENTS:
        try:
            if not await _run_statement(pool, name, sql):
                # Another replica owns this pass. Stop rather than interleave.
                return ran_any
        except Exception as exc:  # noqa: BLE001 - re-raised as a group below
            failures.append(exc)
        else:
            ran_any = True

    try:
        await _publish_watermark_age(pool)
    except Exception as exc:  # noqa: BLE001
        failures.append(exc)

    if failures:
        raise ExceptionGroup("rollup statements failed", failures)
    return True


async def run(pool: AsyncConnectionPool, shutdown: asyncio.Event) -> None:
    while not shutdown.is_set():
        try:
            ran = await run_once(pool)
            PASSES.labels(outcome="ok" if ran else "skipped").inc()
        except Exception as exc:
            PASSES.labels(outcome="error").inc()
            log.error("rollup pass failed", exc_info=exc)

        try:
            await asyncio.wait_for(shutdown.wait(), timeout=INTERVAL_SECONDS)
        except asyncio.TimeoutError:
            pass
