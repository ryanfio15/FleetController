"""Every statement the Fleet API runs, in one file.

Two conventions hold throughout and are what make the authorisation rule
reviewable:

1. **The scope predicate is in the WHERE clause, never in Python.** Each
   statement that touches a vehicle carries

       (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)

   so "an owner cannot see another owner's car" is enforced by the database on
   every path, including the ones added later. An endpoint that forgets it
   fails to compile against these constants rather than quietly over-sharing.

   This is the hand-rolled stand-in for the row-level security policies of
   §6.6. The real thing is `SET LOCAL app.user_id` inside the transaction with
   RLS policies on the tables; moving to it means deleting the predicate from
   these statements, not restructuring the service. Until then the API connects
   as the owning role, so the predicate is the only thing enforcing scope —
   which is exactly why it lives in SQL where it can be read.

2. **Every read of `readings` is bounded — by time, or by vehicle.** It is a
   hypertable with a year's chunks ahead of it, so a scan bounded by neither is
   the one query here capable of hurting a shared database. Bounded is not the
   same as cheap, either, so a time bound is also *no wider than the output can
   use*.

   The second form matters and is easy to miss: `FLEET`'s `last_seen` is a
   correlated `max(ts)` with **no time predicate at all**. It is bounded by the
   scoped vehicle set rather than by time, and `readings_vehicle_ts (vehicle_id,
   ts DESC)` (001_init.sql:50) is what makes that affordable — but *not* free,
   and not O(1) per vehicle. `readings` is a hypertable, so that index exists
   per chunk and `max(ts)` plans as `Limit -> ChunkAppend`, walking chunks
   newest-first until it finds one holding a row for the vehicle. Its real cost
   is **vehicles × chunks-back-to-that-vehicle's-last-reading** — measured on
   migration 004's 85-chunk shape, `shared hit=2` for a car reporting now and
   `hit=86` for one dark a week, so it is most expensive for precisely the
   vehicles you are looking at when something is wrong. See the comment on the
   lateral itself for the whole-statement numbers that still make it the right
   trade, and for the coupling to migration 004's chunk and retention knobs.

   Reaching for a time window there was the mistake that made a car last seen
   five minutes ago report `last_seen: null` and render as "never". The lesson
   is not "unbounded is fine" — it is that a *time* bound was the wrong
   instrument for a question about the past, and that the cheap-looking answer
   produced a wrong one rather than a slow one.

3. **Every interval is built by `make_interval(secs => …)` from a number.** Not
   one of them is a string cast with `::interval`, and that is a rule rather
   than a preference. Formatting a number into interval *text* disconnects the
   validation from the value Postgres parses: Python switches to exponent
   notation below 1e-4, so `f"{hours * 3600} seconds"` rendered 1e-8 hours as
   "3.6e-05 seconds", which the interval parser rejects — an uncaught DataError,
   i.e. a 500, from a plain GET. `make_interval` takes the number itself, so
   there is no text in the middle to disagree about. The rule is uniform even
   where the input is server-side config and could not currently misformat
   (`stale_s`), because the next person to add an interval will copy whatever
   is here.
"""

import math

# A vehicle's current state. One row per vehicle, metrics folded into a JSON
# object so adding a PID to the sim needs no change here (§5.2 — the schema is
# narrow precisely so that vehicles may carry different PID sets).
#
# DISTINCT ON is the right shape for "latest per group" in Postgres: it walks
# the readings_vehicle_ts index backwards and stops at the first row of each
# group, rather than sorting the window and filtering with a row_number().
FLEET = """
WITH scoped AS (
    SELECT v.vehicle_id, v.label, v.owner_id, v.created_at, v.revoked_at
    FROM vehicles v
    WHERE (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
      AND (%(vehicle_id)s::text IS NULL OR v.vehicle_id = %(vehicle_id)s)
),
latest AS (
    SELECT DISTINCT ON (r.vehicle_id, r.metric) r.vehicle_id, r.metric, r.value, r.ts
    FROM readings r
    JOIN scoped s ON s.vehicle_id = r.vehicle_id
    -- `stale_s`, not a 15-minute literal: this CTE feeds the `metrics` object
    -- the grid renders as a vehicle's *current* readout, and a value from ten
    -- minutes ago is not that. DISTINCT ON orders by (vehicle_id, metric, ts
    -- DESC), which only readings_pk provides and where ts is the trailing
    -- column, so this bound is a filter applied across every chunk rather than
    -- a seek — which is precisely why its width matters. The old 15-minute
    -- window therefore read ~20x more of the hypertable to populate a readout
    -- that is only meaningful inside stale_after_seconds anyway.
    --
    -- It does NOT feed `last_seen` — see the lateral join below, and the
    -- comment there for why that distinction had to be made explicitly.
    WHERE r.ts > now() - make_interval(secs => %(stale_s)s)
    ORDER BY r.vehicle_id, r.metric, r.ts DESC
),
open_alerts AS (
    SELECT a.vehicle_id,
           count(*) AS n,
           bool_or(a.severity = 'critical') AS has_critical
    FROM alerts a
    JOIN scoped s ON s.vehicle_id = a.vehicle_id
    WHERE a.closed_at IS NULL
    GROUP BY a.vehicle_id
)
SELECT s.vehicle_id,
       s.label,
       s.owner_id::text                                  AS owner_id,
       s.revoked_at,
       ls.last_seen                                      AS last_seen,
       coalesce(
           jsonb_object_agg(l.metric, round(l.value::numeric, 2))
               FILTER (WHERE l.metric IS NOT NULL),
           '{}'::jsonb
       )                                                 AS metrics,
       coalesce(o.n, 0)                                  AS open_alerts,
       coalesce(o.has_critical, false)                   AS has_critical
FROM scoped s
-- `last_seen` is exact and carries no time window at all, which is the one
-- thing in this statement that must not be bounded.
--
-- It used to be `max(l.ts)` over the `latest` CTE, so narrowing that CTE's
-- window silently narrowed this too: a vehicle whose newest reading was older
-- than stale_after_seconds produced NULL, the API emitted
-- `"last_seen": null`, and `ago()` in app.js rendered the string "never" for a
-- car that had in fact reported five minutes ago. A false statement, on the
-- card an operator is most likely to be looking at — the offline one.
--
-- What this costs, measured rather than assumed — and it is **not** O(1) per
-- vehicle, which an earlier version of this comment claimed.
--
-- readings_vehicle_ts is (vehicle_id, ts DESC) (001_init.sql:50), but `readings`
-- is a hypertable, so there is one such index *per chunk*. `max(ts)` plans as
-- `Limit -> ChunkAppend`, walking chunks newest-first and stopping at the first
-- that holds a row for this vehicle. On an 85-chunk table (migration 004's
-- 2-hour chunks over 7 days of retention):
--
--     a vehicle reporting now      shared hit=2    (84 chunks never executed)
--     a vehicle dark for 7 days    shared hit=86   (walks all of them)
--     a vehicle that never reported shared hit=85
--
-- So the cost is vehicles × chunks-back-to-that-vehicle's-last-reading, and it
-- is worst for exactly the vehicles you look at when something is wrong. It is
-- still clearly the right trade, and that is also measured — whole statement,
-- owner A with 25 vehicles:
--
--     healthy fleet        this form  8.574 ms (hit=10,007)
--                          15-min    62.116 ms (hit=44,367)
--     24 of 25 dark        this form  7.880 ms
--                          15-min     0.677 ms
--
-- Read that honestly: the window is ~12x *faster* when nearly the whole fleet is
-- dark, because there is nothing in the window to scan. What makes this form the
-- better choice is that its cost is flat — set by chunk count — while the
-- window's scales with the live data rate, and the healthy fleet is the case that
-- actually runs, on the default view, on every poll of every open tab. At the
-- plan's real 10-metric load the window's healthy scan is ~3.3x worse again
-- (~148k rows per poll per tab); this form does not move. The degenerate case is
-- hard-capped at ~85 chunks by 004's retention, so the worst case is bounded.
--
-- **Coupled to migration 004, which says nothing about this.** Halving
-- `chunk_time_interval` or raising `readings` retention multiplies this
-- statement's cost *linearly*, because both multiply the chunk count this walks.
-- Anyone retuning those knobs is retuning the default view with them.
--
-- ON true because an aggregate with no GROUP BY always returns exactly one row
-- (NULL when the vehicle has never reported), so this cannot drop or duplicate
-- a scoped vehicle.
LEFT JOIN LATERAL (
    SELECT max(r2.ts) AS last_seen
    FROM readings r2
    WHERE r2.vehicle_id = s.vehicle_id
) ls ON true
LEFT JOIN latest l      ON l.vehicle_id = s.vehicle_id
LEFT JOIN open_alerts o ON o.vehicle_id = s.vehicle_id
GROUP BY s.vehicle_id, s.label, s.owner_id, s.revoked_at, ls.last_seen, o.n, o.has_critical
-- Length first, so the grid reads sim-car-2, sim-car-10 rather than the
-- lexical sim-car-10, sim-car-2. The IDs are pod names (migration 003), so
-- they are `<prefix>-<ordinal>` by construction and this sorts them naturally
-- without parsing anything out of the string.
ORDER BY length(s.vehicle_id), s.vehicle_id
"""

# Downsampled series for the detail view's charts. time_bucket is the reason
# TimescaleDB is in this architecture rather than plain Postgres: one hour of a
# 1 Hz metric is 3600 rows, and the browser wants a couple of hundred.
#
# avg() per bucket, except that a gauge the UI draws as "max coolant" would lie
# under averaging — so the caller picks, and overheat spikes survive the
# downsample.
#
# Both intervals are built by `make_interval(secs => …)` from a bound number,
# not by casting a formatted string. The string form was a real defect, not a
# style point: `f"{hours * 3600} seconds"` renders 1e-8 hours as
# "3.6e-05 seconds", which Postgres's interval parser rejects — so a plain GET
# with a small `hours` became a DataError. Passing the number keeps the
# validation (`gt=0`, the clamp in `series_window`) connected to the value
# Postgres actually evaluates.
SERIES = """
SELECT time_bucket(make_interval(secs => %(bucket_s)s), r.ts) AS ts,
       r.metric,
       round(avg(r.value)::numeric, 2) AS avg,
       round(max(r.value)::numeric, 2) AS max,
       round(min(r.value)::numeric, 2) AS min
FROM readings r
JOIN vehicles v ON v.vehicle_id = r.vehicle_id
WHERE r.vehicle_id = %(vehicle_id)s
  AND r.metric = ANY(%(metrics)s)
  AND r.ts > now() - make_interval(secs => %(window_s)s)
  AND (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
GROUP BY 1, 2
ORDER BY 1
"""

TRIPS = """
SELECT t.trip_id,
       t.vehicle_id,
       t.started_at,
       t.ended_at,
       round(t.distance_km::numeric, 2) AS distance_km,
       round(t.max_speed::numeric, 1)   AS max_speed,
       round(t.max_coolant::numeric, 1) AS max_coolant
FROM trips t
JOIN vehicles v ON v.vehicle_id = t.vehicle_id
WHERE t.vehicle_id = %(vehicle_id)s
  AND (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
ORDER BY t.started_at DESC
LIMIT %(limit)s
"""

# The alerts inbox. `vehicle_id` NULL means the whole (scoped) fleet, which is
# the inbox view; passing one narrows it to the detail page's panel.
ALERTS = """
SELECT a.alert_id,
       a.vehicle_id,
       a.kind,
       a.severity,
       a.opened_at,
       a.closed_at,
       a.acked_at,
       a.acked_by::text AS acked_by,
       a.detail
FROM alerts a
JOIN vehicles v ON v.vehicle_id = a.vehicle_id
WHERE (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
  AND (%(vehicle_id)s::text IS NULL OR a.vehicle_id = %(vehicle_id)s)
  AND (NOT %(only_open)s OR a.closed_at IS NULL)
ORDER BY a.closed_at IS NOT NULL,          -- open first
         a.severity = 'critical' DESC,     -- then critical
         a.opened_at DESC
LIMIT %(limit)s
"""

# Acknowledge. The scope predicate is inside the UPDATE rather than checked
# beforehand, so there is no window between the check and the write, and a
# caller who cannot see the alert simply updates zero rows.
#
# `acked_at IS NULL` is *not* in the predicate: re-acking is idempotent and
# returns the original acknowledgement, which is what a double-clicked button
# should do. Distinguishing "not yours" from "already acked" is what the empty
# result below is for.
ACK = """
UPDATE alerts a
SET acked_at = now(),
    acked_by = %(user_id)s::uuid
FROM vehicles v
WHERE v.vehicle_id = a.vehicle_id
  AND a.alert_id = %(alert_id)s
  AND a.acked_at IS NULL
  AND (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
RETURNING a.alert_id, a.vehicle_id, a.kind, a.severity,
          a.opened_at, a.closed_at, a.acked_at, a.acked_by::text AS acked_by,
          a.detail
"""

# Run when ACK touches nothing, to tell "already acknowledged" (200, return it)
# apart from "no such alert, or not yours" (404). Same predicate, so the 404
# covers both of the latter — see identity.py on why it is not a 403.
ACK_LOOKUP = """
SELECT a.alert_id, a.vehicle_id, a.kind, a.severity,
       a.opened_at, a.closed_at, a.acked_at, a.acked_by::text AS acked_by,
       a.detail
FROM alerts a
JOIN vehicles v ON v.vehicle_id = a.vehicle_id
WHERE a.alert_id = %(alert_id)s
  AND (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
"""

# Fleet-wide counters for the header strip. Deliberately one round trip: the
# UI polls this every few seconds and three separate queries would triple that.
SUMMARY = """
WITH scoped AS (
    SELECT v.vehicle_id FROM vehicles v
    WHERE (%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)
)
SELECT (SELECT count(*) FROM scoped)                                AS vehicles,
       (SELECT count(DISTINCT r.vehicle_id)
          FROM readings r JOIN scoped s ON s.vehicle_id = r.vehicle_id
         WHERE r.ts > now() - make_interval(secs => %(stale_s)s))    AS online,
       (SELECT count(*)
          FROM alerts a JOIN scoped s ON s.vehicle_id = a.vehicle_id
         WHERE a.closed_at IS NULL)                                 AS open_alerts,
       (SELECT count(*)
          FROM alerts a JOIN scoped s ON s.vehicle_id = a.vehicle_id
         WHERE a.closed_at IS NULL AND a.acked_at IS NULL)          AS unacked_alerts,
       (SELECT coalesce(round(sum(t.distance_km)::numeric, 1), 0)
          FROM trips t JOIN scoped s ON s.vehicle_id = t.vehicle_id
         WHERE t.started_at > date_trunc('day', now()))             AS distance_today_km,
       -- 60 seconds as a number, not INTERVAL '1 minute'. The literal was
       -- harmless — server-side, unreachable by caller input — but convention
       -- #3 says *every* interval here is a make_interval, and the argument for
       -- the convention is that the next person copies whatever is already
       -- here. One is the denominator of "readings / min", so it is a semantic
       -- constant rather than a tunable, which is why it is inline rather than
       -- a parameter like stale_s.
       (SELECT count(*)
          FROM readings r JOIN scoped s ON s.vehicle_id = r.vehicle_id
         WHERE r.ts > now() - make_interval(secs => 60))            AS readings_last_minute
"""

READYZ = "SELECT 1"


# --------------------------------------------------------------------------- #
# Parameter shaping for SERIES.
#
# The only Python in this file, and it lives here rather than in main.py for two
# reasons. It decides what SERIES is *given* — the pair of numbers the two
# make_interval calls above receive — so the clamp and the statement are read
# together. And this module imports nothing but the standard library, so the
# clamp is unit-testable with pytest alone, which is what the CI test job has.
# --------------------------------------------------------------------------- #

# One minute. A smaller window is not a smaller query — the bucket floor below
# already pins it to one second — it is just a window no reading can fall in,
# and historically it was the window that produced an exponent-notation
# interval and a 500. `hours: float = Query(gt=0)` admits 1e-8; this is what
# stops that being Postgres's problem.
MIN_WINDOW_HOURS = 1.0 / 60.0


def series_window(
    hours: float, *, max_window_hours: float, max_series_points: int
) -> dict[str, float]:
    """Clamp a caller's `hours` and derive the bucket width from it.

    Returns floats, not strings: `window_seconds` and `bucket_seconds` are
    bound straight into `make_interval(secs => …)`, and float8 is the type that
    function's parameter actually is.

    The bucket is ceil'd, never rounded — rounding down at the boundary puts
    the response one point over `max_series_points` per metric.
    """
    hours = min(max(float(hours), MIN_WINDOW_HOURS), float(max_window_hours))
    window_seconds = hours * 3600.0
    bucket_seconds = float(max(1, math.ceil(window_seconds / max_series_points)))
    return {
        "hours": hours,
        "window_seconds": window_seconds,
        "bucket_seconds": bucket_seconds,
    }
