"""Every rollup statement must bound how much of `readings` it reads.

The structural counterpart to test_fleet_scope.py's
`test_every_vehicle_touching_statement_carries_the_scope_predicate`: there the
invariant is "no statement may over-share", here it is "no statement may
rescan the hypertable". `rollup.run` fires every 60 s against the table taking
500 rows/s, so an unbounded or over-wide scan does not fail — it quietly takes
longer than its own period, passes serialise behind `await run_once`, and trips
and alerts go stale with nothing in the log.

This is the cheapest of the tests A2 asked for and the one with the best
ratio: reviewer A2 noted it would have caught pre-seeded finding P-5 at review
time with no database and no stack, and
`test_the_rule_would_have_rejected_the_statement_p5_was_filed_against` below
holds it to that claim.

No database, no driver — see processor_stubs.py.
"""

import re
from datetime import timedelta

import pytest
from processor_stubs import import_processor

rollup = import_processor("app.rollup")

# `now() - INTERVAL 'x'`: the lower bound of a scan measured from the clock.
# Deliberately not matching `col - INTERVAL 'x'` (as in the trip-gap probe),
# which is correlated to a row and therefore bounded by construction.
_CLOCK_BOUND = re.compile(r"now\(\)\s*-\s*INTERVAL\s*'([^']+)'", re.IGNORECASE)

_UNITS = {
    "second": timedelta(seconds=1),
    "minute": timedelta(minutes=1),
    "hour": timedelta(hours=1),
    "day": timedelta(days=1),
}


def _parse_interval(text: str) -> timedelta:
    count, unit = text.strip().split()
    return int(count) * _UNITS[unit.rstrip("s")]


def clock_bounds(sql: str) -> list[tuple[str, timedelta]]:
    return [(m, _parse_interval(m)) for m in _CLOCK_BOUND.findall(sql)]


def widest_allowed(sql: str) -> timedelta:
    """A statement may only reach past MAX_FIXED_SCAN_MINUTES if it drives its
    lower bound from the `rollup_state` watermark, in which case the ceiling is
    the MAX_SCAN_HOURS backstop rather than the window itself."""
    if "rollup_state" in sql:
        return timedelta(hours=rollup.MAX_SCAN_HOURS)
    return timedelta(minutes=rollup.MAX_FIXED_SCAN_MINUTES)


NAMED = list(rollup.STATEMENTS)
IDS = [name for name, _ in NAMED]


@pytest.mark.parametrize("name, sql", NAMED, ids=IDS)
def test_every_statement_reading_the_hypertable_is_time_bounded(name, sql):
    if "readings" not in sql:
        pytest.skip(f"{name} does not touch readings")
    assert clock_bounds(sql), (
        f"{name} scans `readings` with no now()-relative lower bound; at "
        "500 rows/s that is the whole table and it grows every second"
    )


@pytest.mark.parametrize("name, sql", NAMED, ids=IDS)
def test_no_statement_scans_wider_than_its_configured_horizon(name, sql):
    ceiling = widest_allowed(sql)
    for text, span in clock_bounds(sql):
        assert span <= ceiling, (
            f"{name} reaches back {text!r}, past the {ceiling} ceiling. A window "
            "this wide rescanned every 60 s is finding P-5/A-105; drive the bound "
            "from rollup_state instead of widening the ceiling"
        )


def test_the_rule_would_have_rejected_the_statement_p5_was_filed_against():
    """Holds this file to A2's claim about it.

    The pre-fix TRIPS statement scanned a fixed `now() - INTERVAL '6 hours'`
    with no watermark, which with 1-day chunks read one to two whole chunks —
    43 M rows at 50 cars, 86 M across midnight — every 60 s. If the assertions
    above cannot reject that text, they would not have caught P-5 either.
    """
    pre_fix = """
        SELECT vehicle_id, ts FROM readings
         WHERE metric = 'rpm' AND value > 400
           AND ts > now() - INTERVAL '6 hours'
    """
    bounds = clock_bounds(pre_fix)
    assert bounds, "the statement is bounded, just far too widely"
    assert max(span for _, span in bounds) > widest_allowed(pre_fix)


def test_the_horizon_backstop_is_not_itself_a_full_table_scan():
    assert rollup.MAX_SCAN_HOURS <= 24
    assert rollup.MAX_FIXED_SCAN_MINUTES <= 5


# ------------------------------------------------------------------ structure


def test_trips_is_watermark_driven_not_fixed_window():
    """A-104/A-105. The watermark is what makes the scan narrow *and* what
    stops the window edge from manufacturing trips, so its absence is the
    regression to catch."""
    trips = dict(rollup.STATEMENTS)["trips"]
    assert "rollup_state" in trips
    assert rollup.WATERMARK_SLACK in trips
    assert "s.vehicle_id = r.vehicle_id" in trips, (
        "the watermark is per vehicle: fleet-wide, one car that never parks "
        "holds the window open for the other 49, and model.py:98 keeps an "
        "overheating car driving indefinitely"
    )
    assert "bool_or(is_start = 1)" in trips, "a session the scan caught the tail of is not a trip"


def test_the_session_start_probe_fires_only_at_the_window_edge():
    """A-104 + A-105/CR-3 together, which is the only way either is satisfied.

    A-104 requires that a session start be a property of the data rather than
    of the scan window, so `lag(ts) IS NULL` must never *by itself* mean
    "start" — that is the defect, and it is why the correlated probe exists.
    A-105 requires the probe to be cheap: running it on every row made
    `is_start` 96% of the statement's runtime and put the pass at 15.8 s
    against a 30 s timeout.

    Both hold only in the specific shape below: `lag()` decides every row that
    has a predecessor in the window, and the probe is consulted exactly where
    it does not. Asserting the absence of `lag(` would forbid the fix; asserting
    the presence of the probe alone would allow it back on every row.
    """
    trips = dict(rollup.STATEMENTS)["trips"]

    assert "lag(ts) OVER (PARTITION BY vehicle_id ORDER BY ts)" in trips
    # The probe must sit under a `prev_ts IS NULL` branch, never alone.
    assert "WHEN prev_ts IS NOT NULL" in trips
    probe_at = trips.index("WHEN EXISTS (")
    branch_at = trips.index("WHEN prev_ts IS NOT NULL")
    assert branch_at < probe_at, "the probe must be the IS NULL case, not the whole test"

    # And `lag(ts) IS NULL` must not be a start condition on its own.
    assert "lag(ts) OVER (PARTITION BY vehicle_id ORDER BY ts) IS NULL" not in trips

    assert "MATERIALIZED" in trips, (
        "`is_start` is referenced twice downstream, so an inlined CTE evaluates "
        "the probe twice per row"
    )


def test_the_trip_measurement_join_does_not_pull_every_metric():
    """A-105. `measured` aggregates speed and coolant_temp but joined all ten
    metrics, discarding 80% of joined rows."""
    trips = dict(rollup.STATEMENTS)["trips"]
    assert "s.metric IN ('speed', 'coolant_temp')" in trips


def test_the_watermark_only_ever_moves_forward():
    advance = dict(rollup.STATEMENTS)["trips_watermark"]
    assert "EXCLUDED.watermark > rollup_state.watermark" in advance, (
        "a pass that sees less data than its predecessor must not rewind the "
        "watermark; that would re-scan and re-derive completed trips"
    )


def test_the_watermark_is_never_dragged_forward_to_the_horizon():
    """CR-2. The advance used to wrap its result in
    `greatest(..., now() - MAX_SCAN)`, and `greatest` ignores NULLs, so any
    fleet whose newest completed trip was older than the horizon sat
    permanently *at* the horizon — a wider window than the fixed one A-105 was
    filed against, and the reason a long drive could never come back into view.

    The floor belongs in the scan, not in the stored value."""
    advance = dict(rollup.STATEMENTS)["trips_watermark"]
    trips = dict(rollup.STATEMENTS)["trips"]

    assert "greatest" not in advance.lower()
    assert f"now() - INTERVAL '{rollup.MAX_SCAN_HOURS} hours'" in trips, (
        "the horizon must still bound the scan itself"
    )


def test_the_watermark_is_stored_per_vehicle():
    advance = dict(rollup.STATEMENTS)["trips_watermark"]
    assert "ON CONFLICT (name, vehicle_id)" in advance
    assert "INSERT INTO rollup_state" in advance, (
        "nothing seeds rollup_state any more, so the advance must upsert — "
        "which is why migration 004 grants fleet_writer INSERT on it"
    )


def test_the_scan_horizon_leaves_room_inside_the_statement_timeout():
    """CR-4. The three constants that have to agree.

    A2 measured the shipped statement at ~0.6 s per hour of window at 50 cars
    x 1 Hz. `MAX_SCAN_HOURS` is the only knob left — migration 004 no longer
    seeds a competing one — so the budget is a single multiplication."""
    seconds_per_hour_of_window = 0.6
    worst_case = rollup.MAX_SCAN_HOURS * seconds_per_hour_of_window
    timeout = float(rollup.STATEMENT_TIMEOUT.rstrip("s"))

    assert worst_case < timeout / 4, (
        f"a {rollup.MAX_SCAN_HOURS} h scan is ~{worst_case:.1f} s against a "
        f"{timeout:.0f} s statement_timeout; a pass that trips the timeout "
        "aborts the whole rollup"
    )
    assert worst_case < rollup.INTERVAL_SECONDS / 4, "passes serialise behind run_once"


def test_close_stale_mirrors_the_condition_that_opens_weak_battery():
    """A-107. WEAK_CHARGING opens on `module_voltage < 13.0` *with rpm > 500*;
    CLOSE_STALE dropped the rpm qualifier. A healthy resting battery reads
    12.6 V, which is < 13.0, so the NOT EXISTS always matched, the alert never
    closed, and `alerts_one_open` then blocked every future weak_battery alert
    for that vehicle permanently."""
    close = dict(rollup.STATEMENTS)["close_stale"]
    weak = dict(rollup.STATEMENTS)["weak_charging"]

    assert "e.metric = 'rpm'" in weak and "e.value > 500" in weak
    battery_branch = close.split("a.kind = 'weak_battery'")[1].split("OR (a.kind")[0]
    assert "e.metric = 'rpm'" in battery_branch
    assert "e.value > 500" in battery_branch


def test_a_dtc_episode_can_be_closed():
    """A-108. Nothing ever set `cleared_at`, so 004's partial unique index
    would have pinned the first code a vehicle threw open forever."""
    assert "clear_stale_dtc" in dict(rollup.STATEMENTS)
    clear = dict(rollup.STATEMENTS)["clear_stale_dtc"]
    assert "cleared_at = now()" in clear
    assert "mil_on" in clear


def test_the_pass_holds_a_transaction_scoped_lock():
    """A-102. `pg_try_advisory_lock` is session-scoped: on any statement error
    the `finally` unlock ran inside an aborted transaction, raised
    InFailedSqlTransaction, masked the original error, and left the lock held
    until `max_lifetime` — stalling every replica's rollups behind a `skipped`
    outcome that is also the healthy value for 5 of 6 replicas."""
    import inspect

    body = inspect.getsource(rollup._run_statement)
    assert "pg_try_advisory_xact_lock" in body
    assert "pg_advisory_unlock" not in body, "an xact lock has nothing to release by hand"
    assert "statement_timeout" in body, "A-105: an overrun pass must fail loudly"


def test_a_failing_statement_does_not_roll_back_the_ones_before_it():
    """CR-4, and the reason A-105's `statement_timeout` was not a free change.

    With all six statements in one transaction, a TRIPS overrun rolled back
    `close_stale`'s successful UPDATE *and* the watermark advance — so the next
    pass scanned the identical window, failed identically, and the rollup
    outage sustained itself with no alert opening or closing. The watermark
    advance in particular has to survive a TRIPS failure, because it is what
    lets the next pass do less work."""
    import inspect

    body = inspect.getsource(rollup.run_once)
    assert "_run_statement" in body
    assert "failures.append" in body, "a failed statement must not abandon the rest of the pass"

    # Each statement opens its own connection, so each gets its own transaction.
    per_statement = inspect.getsource(rollup._run_statement)
    assert "pool.connection()" in per_statement
    assert "pool.connection()" not in body
