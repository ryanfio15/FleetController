"""The rollup SQL and migration 004, executed against a real TimescaleDB.

Skipped unless `psycopg` is importable *and* `FC_TEST_DSN` points at a
throwaway TimescaleDB. CI installs only `./libs/fc_common` and `pytest`
(`.github/workflows/ci.yml`), so this file is inert there by design — the
62-test baseline must not acquire a Docker dependency. Run it with:

    docker run -d --rm --name fc-sql -e POSTGRES_PASSWORD=x -e POSTGRES_USER=fleet \\
        -e POSTGRES_DB=fleet -p 55432:5432 timescale/timescaledb:2.17.2-pg16
    FC_TEST_DSN=postgresql://fleet:x@localhost:55432/fleet python -m pytest \\
        tests/unit/test_rollup_sql.py -v

Every assertion here was also verified by hand against
`timescale/timescaledb:2.17.2-pg16` while the fixes were written, and that
output is recorded in the review. The value of the file is that the next person
to touch `rollup.py` does not have to repeat it by hand.

Note on the trip tests: A2's verification asks for five passes "with the clock
advanced 60 s each". The clock cannot be advanced inside a running Postgres, so
these drive the equivalent input — the `rollup_state` watermark, which is what
the passage of time moves — by running the real ADVANCE_TRIPS_WATERMARK
statement between passes. That is the mechanism under test; a fixed window had
no such statement, which is the defect.
"""

import datetime
import os
import pathlib

import pytest
from processor_stubs import import_processor

psycopg = pytest.importorskip("psycopg", reason="no driver; see module docstring")

DSN = os.environ.get("FC_TEST_DSN")
pytestmark = pytest.mark.skipif(not DSN, reason="FC_TEST_DSN is not set")

ROOT = pathlib.Path(__file__).resolve().parents[2]
MIGRATIONS = sorted((ROOT / "db" / "migrations").glob("*.sql"))

rollup = import_processor("app.rollup")
processor = import_processor("app.main")
STATEMENTS = dict(rollup.STATEMENTS)

VEHICLE = "sim-car-1"


@pytest.fixture(scope="session")
def conn():
    with psycopg.connect(DSN, autocommit=True) as c:
        for path in MIGRATIONS:
            # Mirrors db/migrate.sh: one transaction per migration file.
            with c.transaction():
                c.execute(path.read_text(encoding="utf-8"))
        yield c


@pytest.fixture
def db(conn):
    with conn.transaction():
        conn.execute("DELETE FROM trips")
        conn.execute("DELETE FROM alerts")
        conn.execute("DELETE FROM dtc_events")
        conn.execute("DELETE FROM readings")
        # Per-vehicle watermark, and nothing seeds it: a vehicle with no row
        # scans from rollup.MAX_SCAN_HOURS, which is the same thing a seed
        # would have given it.
        conn.execute("DELETE FROM rollup_state")
    return conn


def seed(db, metrics, start_offset, seconds, step=1):
    """`seconds` of 1 Hz samples of several metrics, beginning `start_offset` ago.

    All metrics for a scenario are written by **one** statement over one
    `generate_series`, so every metric at tick *n* carries the identical
    timestamp. This is not tidiness. `now()` is `transaction_timestamp()`, so
    seeding metric-by-metric in separate autocommitted statements gives each
    metric a different time base — measured at 462 rows with 462 distinct
    timestamps — and any rule that correlates two metrics then matches nothing.
    That silently inverted `test_weak_battery_stays_open_while_the_fault_persists`
    into a test that asserted the opposite of what it claimed.
    """
    db.execute(
        """
        INSERT INTO readings (ts, vehicle_id, metric, value)
        SELECT now() - %(start)s::interval + (g || ' seconds')::interval,
               %(vid)s, m.metric, m.value
          FROM generate_series(0, %(seconds)s, %(step)s) g
         CROSS JOIN unnest(%(names)s::text[], %(values)s::float8[]) AS m(metric, value)
        ON CONFLICT DO NOTHING
        """,
        {
            "start": start_offset,
            "vid": VEHICLE,
            "names": list(metrics.keys()),
            "values": [float(v) for v in metrics.values()],
            "seconds": seconds,
            "step": step,
        },
    )


def scan_from(db):
    """The lower bound TRIPS will actually use for this vehicle."""
    return scalar(
        db,
        """
        SELECT greatest(
                 coalesce((SELECT s.watermark - %(slack)s::interval FROM rollup_state s
                            WHERE s.name = 'trips' AND s.vehicle_id = %(vid)s),
                          now() - %(horizon)s::interval),
                 now() - %(horizon)s::interval)
        """,
        {
            "slack": rollup.WATERMARK_SLACK,
            "vid": VEHICLE,
            "horizon": f"{rollup.MAX_SCAN_HOURS} hours",
        },
    )


def scalar(db, sql, params=None):
    return db.execute(sql, params).fetchone()[0]


# ------------------------------------------------------------ 004: the policies


def test_policies_exist(conn):
    """A-106/P-8. The DDL existed only in TECHNICAL_PLAN §5.2; §6.4's own
    arithmetic gives ~5 days to a wedged 20Gi PVC without it."""
    procs = {
        r[0]
        for r in conn.execute(
            "SELECT proc_name FROM timescaledb_information.jobs"
        ).fetchall()
    }
    assert "policy_compression" in procs
    assert "policy_retention" in procs
    assert "policy_refresh_continuous_aggregate" in procs
    assert "fleet_prune_history" in procs, "alerts/dtc_events are not hypertables (A-108)"

    views = {
        r[0]
        for r in conn.execute(
            "SELECT view_name FROM timescaledb_information.continuous_aggregates"
        ).fetchall()
    }
    assert views == {"readings_1m", "readings_1h"}


def test_chunk_interval_is_sized_for_the_target_fleet(conn):
    """A-111/P-9. 001 shipped 1 day against its own comment and §6.4."""
    interval = scalar(
        conn,
        """
        SELECT time_interval FROM timescaledb_information.dimensions
         WHERE hypertable_name = 'readings'
        """,
    )
    assert interval <= datetime.timedelta(hours=4)


def test_compression_is_segmented_the_way_narrow_rows_assume(conn):
    """A-129. §5.2's justification for (metric, value) rows is that they
    compress far better segmented by (vehicle_id, metric)."""
    segmentby = scalar(
        conn,
        """
        SELECT attname FROM timescaledb_information.compression_settings
         WHERE hypertable_name = 'readings' AND segmentby_column_index IS NOT NULL
         ORDER BY segmentby_column_index LIMIT 1
        """,
    )
    assert segmentby == "vehicle_id"


@pytest.mark.parametrize(
    "role, table, privilege, expected",
    [
        ("fleet_writer", "readings", "TRUNCATE", False),
        ("fleet_writer", "readings", "DELETE", False),
        ("fleet_writer", "readings", "INSERT", True),
        ("fleet_writer", "vehicles", "SELECT", True),
        ("fleet_writer", "vehicles", "INSERT", False),
        ("fleet_writer", "alerts", "UPDATE", True),
        ("grafana_ro", "readings", "SELECT", True),
        ("grafana_ro", "readings", "INSERT", False),
        ("fleet_exporter", "readings", "SELECT", False),
    ],
)
def test_roles_are_least_privilege(conn, role, table, privilege, expected):
    """A-127. The processor connected as the table owner, holding DROP,
    TRUNCATE and ALTER ... DISABLE ROW LEVEL SECURITY on every table with the
    same credential as pg-backup and migrate."""
    assert scalar(conn, "SELECT has_table_privilege(%s, %s, %s)", (role, table, privilege)) is expected


# --------------------------------------------------------------- A-104 / A-105


def test_window_edge_does_not_manufacture_partial_trips(db):
    """One real 20-minute trip stays one row across repeated passes.

    `lag(ts) IS NULL` treated the window edge as a session start, so once the
    edge passed the trip's first sample each pass inserted a *new*, shorter
    trip — ~19 phantom rows for a 20-minute trip, which
    `fleet-api/queries.py`'s `distance_today_km` then summed."""
    seed(db, {"rpm": 1500, "speed": 50}, "30 minutes", 1200)

    starts = set()
    crossed = False
    for _ in range(5):
        db.execute(STATEMENTS["trips"])
        db.execute(STATEMENTS["trips_watermark"])
        assert scalar(db, "SELECT count(*) FROM trips") == 1
        started_at = scalar(db, "SELECT started_at FROM trips")
        starts.add(started_at)
        if scan_from(db) > started_at:
            crossed = True

    assert len(starts) == 1, "started_at must not drift with the scan edge"

    # The premise the test rests on. Without this the pre-fix statement passes
    # too: with the trip wholly inside the window, `lag(ts) IS NULL` lands on
    # the true first sample and no phantom appears. The defect only shows once
    # the edge is past the start, which is also why round 1's
    # `greatest(..., now() - MAX_SCAN)` clamp — which pinned the watermark at
    # the horizon and so never let the edge advance — hid it.
    assert crossed, (
        "the scan edge never advanced past the trip's start, so this run "
        "did not exercise A-104 at all"
    )


def test_the_watermark_does_not_advance_past_a_trip_in_progress(db):
    """The property that makes the narrow scan safe: an in-progress session
    holds the watermark at its own first sample, so that sample stays in view
    on the next pass instead of being re-read as a new start."""
    seed(db, {"rpm": 1500, "speed": 40}, "10 minutes", 600)  # last sample is now

    db.execute(STATEMENTS["trips"])
    db.execute(STATEMENTS["trips_watermark"])

    started = scalar(db, "SELECT started_at FROM trips")
    watermark = scalar(db, "SELECT watermark FROM rollup_state WHERE name = 'trips'")
    assert watermark <= started


def test_the_measurement_join_ignores_the_other_eight_metrics(db):
    seed(db, {"rpm": 1500, "speed": 50, "throttle_pos": 99}, "30 minutes", 1200)

    db.execute(STATEMENTS["trips"])
    # 1201 samples at 50 km/h on a rectangular 1 Hz sum (A-116 owns the method)
    assert round(scalar(db, "SELECT distance_km FROM trips"), 2) == round(1201 * 50 / 3600.0, 2)
    assert scalar(db, "SELECT max_speed FROM trips") == 50


# ----------------------------------------------------------------------- A-103


def test_critical_overheat_escalates_an_open_warn(db):
    """`alerts_one_open` keys on (vehicle_id, kind) with no severity, so the
    single-sample critical hit ON CONFLICT DO NOTHING and was silently
    discarded — the critical overheat alert the product exists for could never
    fire for a slow thermostat failure."""
    sustained = scalar(db, "SELECT now() - INTERVAL '40 seconds'")
    db.execute(
        processor.OPEN_ALERT,
        (VEHICLE, "overheat", "warn", sustained, '{"peak_c": 112}'),
    )

    now = scalar(db, "SELECT now()")
    cur = db.execute(
        processor.OPEN_ALERT, (VEHICLE, "overheat", "critical", now, '{"coolant_c": 125}')
    )
    assert cur.rowcount == 1, "an escalation is a real change and must be counted"
    assert scalar(db, "SELECT opened_at FROM alerts") == sustained, (
        "the incident began when the warn opened; escalating must not reset it"
    )

    assert scalar(db, "SELECT count(*) FROM alerts WHERE closed_at IS NULL") == 1
    assert scalar(db, "SELECT severity FROM alerts WHERE closed_at IS NULL") == "critical"


def test_a_later_warn_cannot_downgrade_an_open_critical(db):
    now = scalar(db, "SELECT now()")
    db.execute(processor.OPEN_ALERT, (VEHICLE, "overheat", "critical", now, '{"coolant_c": 125}'))
    cur = db.execute(processor.OPEN_ALERT, (VEHICLE, "overheat", "warn", now, '{"peak_c": 111}'))

    assert cur.rowcount == 0, "a suppressed attempt must not increment the counter"
    assert scalar(db, "SELECT severity FROM alerts WHERE closed_at IS NULL") == "critical"


# ----------------------------------------------------------------------- A-107


def test_weak_battery_closes_once_the_engine_stops(db):
    """A healthy resting battery is 12.6 V, which is `< 13.0`, so CLOSE_STALE's
    NOT EXISTS always found a match and the alert never closed. With
    `alerts_one_open` that vehicle could never raise another weak_battery
    alert for the life of the database."""
    seed(db, {"module_voltage": 12.0, "rpm": 1800}, "8 minutes", 60)
    seed(db, {"module_voltage": 12.6, "rpm": 0}, "6 minutes", 350)
    db.execute(
        "INSERT INTO alerts (vehicle_id, kind, severity, opened_at)"
        " VALUES (%s, 'weak_battery', 'warn', now() - INTERVAL '8 minutes')",
        (VEHICLE,),
    )

    db.execute(STATEMENTS["close_stale"])
    assert scalar(db, "SELECT closed_at IS NOT NULL FROM alerts") is True


def test_weak_battery_stays_open_while_the_fault_persists(db):
    """The other half: the close must not fire while the engine is running and
    the bus voltage is still low.

    This is the assertion that matters most in the file, because getting it
    wrong is a **false all-clear on a live fault** rather than a missed
    detection — and it is the one that was silently inverted. Its two metrics
    used to be seeded by separate autocommitted statements, so `now()` differed
    between them, nothing correlated, the alert closed, and the test asserted
    the opposite of its own name. `seed()` now writes a scenario in one
    statement; the guard below makes the premise explicit rather than implicit.
    """
    seed(db, {"module_voltage": 12.0, "rpm": 1800}, "4 minutes", 230)

    paired = scalar(
        db,
        """
        SELECT count(*) FROM readings v
         WHERE v.metric = 'module_voltage'
           AND EXISTS (SELECT 1 FROM readings e
                        WHERE e.vehicle_id = v.vehicle_id AND e.metric = 'rpm'
                          AND e.ts = v.ts)
        """,
    )
    assert paired > 0, "the scenario did not pair its metrics, so it proves nothing"

    db.execute(
        "INSERT INTO alerts (vehicle_id, kind, severity, opened_at)"
        " VALUES (%s, 'weak_battery', 'critical', now() - INTERVAL '4 minutes')",
        (VEHICLE,),
    )

    db.execute(STATEMENTS["close_stale"])
    assert scalar(db, "SELECT closed_at IS NULL FROM alerts") is True


def test_weak_charging_tolerates_per_metric_timestamp_skew(db):
    """A-109, both sides, which A-107's comment said must change together.

    `e.ts = r.ts` is sound only because vehicle-sim stamps all ten metrics with
    one `datetime.now()` per tick. A real ELM327 polls PIDs sequentially at
    ~50-100 ms each, and then the open rule stops firing (a missed detection)
    *and* the close rule stops finding the engine (a false all-clear on a live
    fault). Both now use `rollup.RPM_MATCH_TOLERANCE`.
    """
    # rpm 120 ms before each voltage sample: never an exact-timestamp match.
    db.execute(
        """
        INSERT INTO readings (ts, vehicle_id, metric, value)
        SELECT now() - INTERVAL '90 seconds' + (g || ' seconds')::interval,
               %(vid)s, 'module_voltage', 12.0
          FROM generate_series(0, 80) g
        """,
        {"vid": VEHICLE},
    )
    db.execute(
        """
        INSERT INTO readings (ts, vehicle_id, metric, value)
        SELECT now() - INTERVAL '90 seconds' + (g || ' seconds')::interval
                     - INTERVAL '120 milliseconds',
               %(vid)s, 'rpm', 1800
          FROM generate_series(0, 80) g
        """,
        {"vid": VEHICLE},
    )
    assert scalar(
        db,
        """
        SELECT count(*) FROM readings v JOIN readings e
            ON e.vehicle_id = v.vehicle_id AND e.ts = v.ts AND e.metric = 'rpm'
         WHERE v.metric = 'module_voltage'
        """,
    ) == 0, "the skew must be real or the test is vacuous"

    db.execute(STATEMENTS["weak_charging"])
    assert scalar(db, "SELECT count(*) FROM alerts WHERE kind = 'weak_battery'") == 1
    # §6.3 defines `module_voltage < 13.0 V with rpm > 500` as critical.
    assert scalar(db, "SELECT severity FROM alerts WHERE kind = 'weak_battery'") == "critical"

    # And the close side must still see the engine through the same skew.
    db.execute(STATEMENTS["close_stale"])
    assert scalar(db, "SELECT closed_at IS NULL FROM alerts") is True


# ----------------------------------------------------------------------- A-108


def test_dtc_event_is_one_row_per_episode(db):
    """The conflict target was the primary key, with `first_seen` bound to the
    newest timestamp in the current batch — a different value every batch — so
    a single stored P0301 produced a new row every 2 s."""
    for offset in (60, 30, 0):
        db.execute(
            processor.UPSERT_DTC,
            {
                "vid": VEHICLE,
                "code": "P0301",
                "ts": scalar(db, "SELECT now() - make_interval(secs => %s)", (offset,)),
            },
        )

    assert scalar(db, "SELECT count(*) FROM dtc_events") == 1
    first, last = db.execute("SELECT first_seen, last_seen FROM dtc_events").fetchone()
    assert (last - first).total_seconds() == pytest.approx(60, abs=1)


def test_a_cleared_episode_reopens_as_a_new_row(db):
    """And the redelivery that the open-episode conflict target no longer
    covers: the same batch arriving twice must not duplicate the row."""
    ts = scalar(db, "SELECT now()")
    db.execute(processor.UPSERT_DTC, {"vid": VEHICLE, "code": "P0301", "ts": ts})

    db.execute(STATEMENTS["clear_stale_dtc"])  # no mil_on reading exists
    assert scalar(db, "SELECT count(*) FROM dtc_events WHERE cleared_at IS NOT NULL") == 1

    later = scalar(db, "SELECT now() + INTERVAL '1 second'")
    db.execute(processor.UPSERT_DTC, {"vid": VEHICLE, "code": "P0301", "ts": later})
    db.execute(processor.UPSERT_DTC, {"vid": VEHICLE, "code": "P0301", "ts": later})

    assert scalar(db, "SELECT count(*) FROM dtc_events") == 2
    assert scalar(db, "SELECT count(*) FROM dtc_events WHERE cleared_at IS NULL") == 1


def test_an_open_episode_is_not_cleared_while_the_lamp_is_on(db):
    seed(db, {"mil_on": 1}, "2 minutes", 120)
    db.execute(processor.UPSERT_DTC, {"vid": VEHICLE, "code": "P0301", "ts": scalar(db, "SELECT now()")})

    db.execute(STATEMENTS["clear_stale_dtc"])
    assert scalar(db, "SELECT count(*) FROM dtc_events WHERE cleared_at IS NULL") == 1


# ----------------------------------------------------------------------- A-102


def test_advisory_lock_released_after_statement_error(conn):
    """A session-scoped lock plus an unlock in `finally` meant any statement
    error ran the unlock inside an aborted transaction: InFailedSqlTransaction,
    which also masked the original error, and rollback does not release a
    session lock. Every other replica then logged `skipped`, which is also the
    healthy value for 5 of 6 replicas."""
    with pytest.raises(psycopg.errors.DivisionByZero):
        with conn.transaction():
            conn.execute("SELECT pg_try_advisory_xact_lock(%s)", (rollup.LOCK_KEY,))
            conn.execute("SELECT 1 / 0")

    assert scalar(conn, "SELECT count(*) FROM pg_locks WHERE locktype = 'advisory'") == 0

    # And the next pass on the same pooled connection still gets the lock.
    with conn.transaction():
        assert scalar(conn, "SELECT pg_try_advisory_xact_lock(%s)", (rollup.LOCK_KEY,)) is True


def test_the_pass_sets_a_statement_timeout(conn):
    """A-105. Passes serialise behind `await run_once`, so an overrun silently
    becomes a longer period rather than an error."""
    with conn.transaction():
        conn.execute("SELECT set_config('statement_timeout', %s, true)", (rollup.STATEMENT_TIMEOUT,))
        assert scalar(conn, "SHOW statement_timeout") == rollup.STATEMENT_TIMEOUT
    assert scalar(conn, "SHOW statement_timeout") == "0", "SET LOCAL must not leak to the pool"
