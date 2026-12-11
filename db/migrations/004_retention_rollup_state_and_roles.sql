-- FleetController 004 — retention, compression, continuous aggregates, the
-- rollup watermark, and three least-privilege login roles.
--
-- Reviewed as cluster CL-4 of review/findings.md and signed off at full scope.
-- Findings closed here: A-104, A-105, A-106, A-108, A-111, A-127, plus the
-- roles B-201/B-211 need.
--
-- A-103 is deliberately NOT here. Its preferred fix escalates an open warn in
-- place (`ON CONFLICT ... DO UPDATE`) rather than adding `severity` to
-- `alerts_one_open`, so it lives entirely in stream-processor's OPEN_ALERT.
-- `alerts_one_open` is unchanged on purpose: one open alert per
-- (vehicle, kind) is the invariant the escalation relies on.
--
-- Everything in this file is idempotent and re-runnable: migrate.sh tracks
-- migrations by filename only, so a half-applied 004 must be safe to replay.
-- `--single-transaction` is honoured throughout; every statement below was
-- verified to run inside a transaction block against
-- timescale/timescaledb:2.17.2-pg16 (continuous aggregates only qualify
-- because they are declared WITH NO DATA — a WITH DATA continuous aggregate
-- cannot be created in a transaction, and the first refresh is the policy's
-- job anyway).

-- ============================================================ rollup state ==
-- A-104/A-105. The rollup's TRIPS statement used to rescan a fixed
-- `now() - INTERVAL '6 hours'` window every 60 s. Two defects fell out of
-- that: once the window edge passed a trip's true first sample the statement
-- treated the edge as a session start and inserted a *new*, shorter trip on
-- every pass (~40,000 phantom rows/day at 50 cars, multi-counted by
-- `distance_today_km`); and the window itself was one to two whole day-chunks,
-- 43-86 M rows per pass.
--
-- The watermark is the fix for both. The rollup scans from
-- `watermark - 10 minutes` instead of a fixed 6 hours, and advances the
-- watermark to the end of the newest *completed* session. An in-progress trip
-- holds the watermark back, which is exactly the behaviour that keeps its
-- first sample inside the scan.
-- The watermark is **per vehicle**. A fleet-wide one is pinned by whichever
-- car has been driving longest, and `vehicle-sim/app/model.py:98` keeps an
-- overheating car driving indefinitely — so the documented
-- `./fc.sh fault overheat` demo is enough to hold the window open for the
-- other 49 cars at once.
CREATE TABLE IF NOT EXISTS rollup_state (
    name       TEXT        NOT NULL,
    vehicle_id TEXT        NOT NULL REFERENCES vehicles ON DELETE CASCADE,
    watermark  TIMESTAMPTZ NOT NULL,
    updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (name, vehicle_id)
);

-- Deliberately **not** seeded. A vehicle with no row scans from the rollup's
-- own floor, `now() - rollup.MAX_SCAN_HOURS`, which is identical to what a
-- seeded row would give it. The previous version seeded `now() - 6 hours`
-- here, which created a second constant that had to agree with
-- `rollup.MAX_SCAN_HOURS` and `rollup.STATEMENT_TIMEOUT` — and did not: on a
-- database with history, that seed alone put the first pass after this
-- migration at roughly 100 s against a 30 s statement timeout, which aborted
-- the whole pass and left the watermark unadvanced so every later pass
-- repeated it. There is now one number, in one place, in rollup.py.

-- =================================================================== index ==
-- A-105. `readings_pk` and `readings_vehicle_ts` are both vehicle_id-leading
-- and Postgres 16 has no index skip-scan, so nothing could serve the rollup's
-- metric-leading predicate (`metric = 'rpm' AND value > 400 AND ts > ...`) and
-- the planner fell back to Timescale's default (ts DESC) index or a chunk seq
-- scan. INCLUDE keeps it index-only for the TRIPS session scan.
--
-- This does NOT replace `readings_vehicle_ts` (pre-seeded finding P-10 was
-- refuted): four statements need (vehicle_id, ts-range) with no metric
-- predicate. Both indexes are required.
CREATE INDEX IF NOT EXISTS readings_metric_ts
    ON readings (metric, ts DESC) INCLUDE (vehicle_id, value);

-- ============================================================== dtc_events ==
-- A-108. The upsert in stream-processor conflicted on the primary key
-- (vehicle_id, code, first_seen) while binding first_seen to the newest
-- timestamp *in the current batch* — so the conflict target could never match
-- and a single stored P0301 produced a fresh row every 2 s (~2.1 M rows/day at
-- 50 cars), each with first_seen = last_seen.
--
-- Key the upsert on the open episode instead. Before the unique index can
-- exist, the duplicates the dead upsert already created have to be collapsed:
-- keep the earliest open episode per (vehicle_id, code), carry the newest
-- sighting onto it, and retire the rest at their own last sighting. Both
-- statements are no-ops on a database that never ran the broken upsert.
WITH agg AS (
    SELECT vehicle_id, code,
           min(first_seen) AS keep_first,
           max(last_seen)  AS newest
    FROM dtc_events
    WHERE cleared_at IS NULL
    GROUP BY vehicle_id, code
)
UPDATE dtc_events d
   SET last_seen = a.newest
  FROM agg a
 WHERE d.cleared_at IS NULL
   AND d.vehicle_id = a.vehicle_id
   AND d.code       = a.code
   AND d.first_seen = a.keep_first
   AND d.last_seen  < a.newest;

WITH agg AS (
    SELECT vehicle_id, code, min(first_seen) AS keep_first
    FROM dtc_events
    WHERE cleared_at IS NULL
    GROUP BY vehicle_id, code
)
UPDATE dtc_events d
   SET cleared_at = d.last_seen
  FROM agg a
 WHERE d.cleared_at IS NULL
   AND d.vehicle_id = a.vehicle_id
   AND d.code       = a.code
   AND d.first_seen > a.keep_first;

-- This index is also what rollup.CLEAR_STALE_DTC scans: it closes an episode
-- when no `mil_on >= 1` reading has arrived for 5 minutes, and enumerating the
-- open episodes is a scan of this partial index. No second index on
-- `last_seen` is needed — nothing filters on it, and dtc_events is a table
-- this migration exists to stop over-writing.
CREATE UNIQUE INDEX IF NOT EXISTS dtc_events_open
    ON dtc_events (vehicle_id, code) WHERE cleared_at IS NULL;

-- ========================================================= chunk sizing ==
-- A-111 (pre-seeded P-9). 001 shipped `chunk_time_interval => INTERVAL '1 day'`
-- with a comment two lines above saying to drop it to 1-4 hours past ~10 cars;
-- the project targets 50. Day-granularity chunks are also what turned the
-- rollup's 6-hour window into a 43 M-row read, and they blunt compression
-- granularity because a chunk only compresses once closed.
--
-- Affects new chunks only, so this is safe with live data. Note before you
-- change it: `fleet-api/app/queries.py`'s FLEET statement — the default view —
-- costs one chunk scan per chunk in its window, so halving this interval or
-- raising `readings` retention below multiplies that query's cost linearly.
SELECT set_chunk_time_interval('readings', INTERVAL '2 hours');

-- ============================================== compression and retention ==
-- A-106 (pre-seeded P-8). §6.4 calls these mandatory and §5.2 writes the DDL,
-- but no migration ever contained it: 500 rows/s x 86,400 x ~70 B is 3-4 GB/day
-- against a 20Gi PVC, about five days to a wedged database.
--
-- `segmentby = (vehicle_id, metric)` is the whole justification for 001's
-- narrow (metric, value) rows, so until this lands those rows pay their storage
-- cost and collect none of the benefit.
--
-- compress_after (24 h) is deliberately well above the sim's 30-minute
-- store-and-forward buffer, so a backfill after a NATS outage never has to
-- decompress a chunk.
ALTER TABLE readings SET (
    timescaledb.compress,
    timescaledb.compress_segmentby = 'vehicle_id, metric',
    timescaledb.compress_orderby   = 'ts DESC'
);

SELECT add_compression_policy('readings', INTERVAL '24 hours', if_not_exists => TRUE);
SELECT add_retention_policy('readings',   INTERVAL '7 days',   if_not_exists => TRUE);

-- ======================================================== 1m aggregate ==
-- A-106. Without these the API's `res=1m|1h` contract is served by
-- `time_bucket` over raw rows, so a 24-hour chart scans 864,000 rows per
-- metric per vehicle. §G6: raw 7 days, 1m for 90 days, 1h for a year.
CREATE MATERIALIZED VIEW IF NOT EXISTS readings_1m
WITH (timescaledb.continuous) AS
    SELECT time_bucket('1 minute', ts) AS bucket,
           vehicle_id,
           metric,
           avg(value)   AS avg,
           min(value)   AS min,
           max(value)   AS max,
           count(*)     AS n
    FROM readings
    GROUP BY 1, 2, 3
WITH NO DATA;

SELECT add_continuous_aggregate_policy('readings_1m',
    start_offset      => INTERVAL '3 hours',
    end_offset        => INTERVAL '1 minute',
    schedule_interval => INTERVAL '1 minute',
    if_not_exists     => TRUE);

SELECT add_retention_policy('readings_1m', INTERVAL '90 days', if_not_exists => TRUE);

-- ======================================================== 1h aggregate ==
-- Hierarchical: rolls up from readings_1m rather than from raw readings, so
-- the hourly refresh never touches the write path. `avg` has to be re-weighted
-- by the per-minute sample count — averaging an average would weight a minute
-- with 3 samples the same as one with 60.
CREATE MATERIALIZED VIEW IF NOT EXISTS readings_1h
WITH (timescaledb.continuous) AS
    SELECT time_bucket('1 hour', bucket) AS bucket,
           vehicle_id,
           metric,
           sum(avg * n) / nullif(sum(n), 0) AS avg,
           min(min)                        AS min,
           max(max)                        AS max,
           sum(n)                          AS n
    FROM readings_1m
    GROUP BY 1, 2, 3
WITH NO DATA;

SELECT add_continuous_aggregate_policy('readings_1h',
    start_offset      => INTERVAL '3 days',
    end_offset        => INTERVAL '1 hour',
    schedule_interval => INTERVAL '1 hour',
    if_not_exists     => TRUE);

SELECT add_retention_policy('readings_1h', INTERVAL '365 days', if_not_exists => TRUE);

-- ============================================ retention for the flat tables ==
-- A-106, the half §5.2 missed. `alerts` and `dtc_events` are plain tables, not
-- hypertables, so `add_retention_policy` cannot apply to either, and neither
-- can be converted without losing its BIGSERIAL primary key (a hypertable
-- requires every unique index to include the partitioning column).
--
-- The live row count of both is already bounded by a partial unique index —
-- `alerts_one_open` and 004's `dtc_events_open` — so only the closed/cleared
-- history grows without limit. A user-defined action on the same Timescale job
-- scheduler that runs the compression and retention policies is enough, and it
-- keeps "what prunes this database" in one place (`timescaledb_information.jobs`).
CREATE OR REPLACE PROCEDURE fleet_prune_history(job_id INT, config JSONB)
LANGUAGE plpgsql AS $$
DECLARE
    keep INTERVAL := INTERVAL '90 days';
BEGIN
    DELETE FROM alerts
     WHERE closed_at IS NOT NULL
       AND closed_at < now() - keep;

    DELETE FROM dtc_events
     WHERE cleared_at IS NOT NULL
       AND cleared_at < now() - keep;

    -- Trips are tiny (one row per session, not per sample) but unbounded, and
    -- they outlive the readings they were derived from by design. Keep them as
    -- long as the 1h aggregate.
    DELETE FROM trips
     WHERE ended_at IS NOT NULL
       AND ended_at < now() - INTERVAL '365 days';
END;
$$;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1 FROM timescaledb_information.jobs
         WHERE proc_name = 'fleet_prune_history'
    ) THEN
        PERFORM add_job('fleet_prune_history', INTERVAL '1 day');
    END IF;
END $$;

-- =================================================================== roles ==
-- A-127 (escalated accepted risk) plus the roles B-201/B-211 need.
--
-- Every component currently connects as `fleet`, which owns every table. §5.3
-- documents the hazard for the API ("must not be the table owner, or it
-- bypasses RLS silently") but nothing scheduled a role for the *processor* —
-- the component downstream of untrusted device input — which needs SELECT on
-- `vehicles` and INSERT/UPDATE on four tables yet holds DROP, TRUNCATE and
-- ALTER ... DISABLE ROW LEVEL SECURITY on all of them, with the same
-- credential as pg-backup and migrate.
--
-- No passwords here, deliberately. A migration is checked into git; a password
-- in it is a committed secret. These roles are created LOGIN with a NULL
-- password, so each deployment must run
--
--     ALTER ROLE <role> PASSWORD '<from the Secret>';
--
-- before anything can connect as them **over the network**. Creating the roles
-- here is what lets the manifests reference them at all.
--
-- Be precise about what the NULL password does and does not protect, because
-- an earlier version of this comment overstated it. The postgres base image
-- ships a pg_hba.conf of
--
--     local all all                  trust
--     host  all all 127.0.0.1/32     trust
--     host  all all ::1/128          trust
--     host  all all all              scram-sha-256
--
-- so a NULL-password LOGIN role authenticates with **no credential at all**
-- over the local socket and over loopback; only the remote path requires
-- scram. This is not a new exposure: those same `trust` lines already hand out
-- `fleet` — the superuser and table owner — to anything running inside the
-- timescaledb pod, so each role below is strictly less than what was already
-- reachable there.
--
-- It has a useful corollary. The postgres_exporter sidecar in
-- deploy/k8s/base/timescaledb.yaml connects over 127.0.0.1, so it can be
-- repointed at `fleet_exporter` with no password and no new Secret key.
DO $$
DECLARE
    r TEXT;
BEGIN
    FOREACH r IN ARRAY ARRAY['fleet_writer', 'fleet_api', 'grafana_ro', 'fleet_exporter'] LOOP
        IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = r) THEN
            EXECUTE format('CREATE ROLE %I LOGIN', r);
        END IF;
        EXECUTE format('GRANT CONNECT ON DATABASE %I TO %I', current_database(), r);
        EXECUTE format('GRANT USAGE ON SCHEMA public TO %I', r);
    END LOOP;
END $$;

-- fleet_writer — the stream-processor. Exactly the verbs rollup.py and
-- main.py issue, and nothing else: no DELETE, no TRUNCATE, no DDL, no
-- ownership. GRANT on a hypertable propagates to its chunks automatically,
-- including chunks created later.
GRANT SELECT                 ON vehicles     TO fleet_writer;
GRANT SELECT, INSERT         ON readings     TO fleet_writer;
GRANT SELECT, INSERT, UPDATE ON trips        TO fleet_writer;
GRANT SELECT, INSERT, UPDATE ON alerts       TO fleet_writer;
GRANT SELECT, INSERT, UPDATE ON dtc_events   TO fleet_writer;
-- INSERT included: the watermark is per vehicle and nothing seeds it, so
-- ADVANCE_TRIPS_WATERMARK upserts the row the first time a vehicle completes
-- a trip. An earlier version of this file withheld INSERT, which would have
-- failed at runtime with `permission denied` the first time any car drove.
GRANT SELECT, INSERT, UPDATE ON rollup_state TO fleet_writer;

-- trips.trip_id and alerts.alert_id are BIGSERIAL, so an INSERT also needs the
-- sequence.
GRANT USAGE, SELECT ON SEQUENCE trips_trip_id_seq   TO fleet_writer;
GRANT USAGE, SELECT ON SEQUENCE alerts_alert_id_seq TO fleet_writer;

-- A-127, fleet-api. A fourth role, because none of the other three fits the
-- read path: `grafana_ro` is read-only so it cannot serve
-- POST /alerts/{id}/ack, and `fleet_writer` can INSERT into `readings`, which
-- an API reachable from a browser must never be able to do. The original
-- finding recorded fleet-api as out of scope on the grounds that §5.3's RLS
-- hazard is owned elsewhere; that is still true of the *owner* question, but
-- it left this consumer with no role to move to at all.
--
-- Exactly SELECT on the five tables the queries read, plus UPDATE on `alerts`
-- for the ack. No INSERT anywhere, no sequences, and nothing on `rollup_state`
-- — the read path has no business in the rollup's bookkeeping.
--
-- This does not close §6.6: the scope predicate in queries.py is still the only
-- thing enforcing per-owner visibility, because this role is not the table
-- owner but there are no RLS policies for it to be subject to either. What it
-- does close is "an SQL injection in the read path can write telemetry".
GRANT SELECT ON vehicles, readings, trips, alerts, dtc_events TO fleet_api;
GRANT UPDATE ON alerts TO fleet_api;

-- A2's step 5, the trap that bites six months later. Table-level GRANTs apply
-- only to tables that exist *now*, so a 005 adding a table the processor
-- writes would fail at runtime with `permission denied` and nothing would have
-- warned. Default privileges attach to tables created later by this owner.
--
-- Note what is deliberately absent: DELETE and TRUNCATE. The property A-127
-- actually protects — that the component downstream of untrusted device input
-- cannot destroy data — therefore holds for future tables too, not just the
-- five that exist today. The narrower per-table grants above remain the source
-- of truth for those five; a future migration adding a table the processor
-- must *not* write should REVOKE explicitly rather than rely on silence.
--
-- `current_user` rather than a literal `fleet`: default privileges are keyed to
-- the granting role, and this migration runs as POSTGRES_USER, which is not
-- guaranteed to be named `fleet`. Getting that wrong fails silently — the
-- statement succeeds and simply never applies.
--
-- `grafana_ro` needs nothing here: `pg_read_all_data` is a role attribute, not
-- a grant, so it covers future tables automatically.
DO $$
BEGIN
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
        'GRANT SELECT, INSERT, UPDATE ON TABLES TO fleet_writer',
        current_user);
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
        'GRANT USAGE, SELECT ON SEQUENCES TO fleet_writer',
        current_user);
    EXECUTE format(
        'ALTER DEFAULT PRIVILEGES FOR ROLE %I IN SCHEMA public '
        'GRANT SELECT ON TABLES TO fleet_api',
        current_user);
END $$;

-- grafana_ro — the Grafana datasource, which today authenticates as the
-- superuser and table owner, which is what turns anonymous-Admin Grafana into
-- arbitrary SQL (`DROP TABLE readings`, `COPY ... FROM PROGRAM`). Read-only
-- across the schema and across the continuous aggregates' internal
-- materialisation hypertables, which a per-table GRANT on the view would miss.
GRANT pg_read_all_data TO grafana_ro;

-- fleet_exporter — postgres_exporter. pg_monitor is pg_read_all_settings +
-- pg_read_all_stats + pg_stat_scan_tables: every statistics view an exporter
-- reads, and no table data.
GRANT pg_monitor TO fleet_exporter;
