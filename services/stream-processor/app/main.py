"""stream-processor — JetStream pull consumer → TimescaleDB.

Stateless by design. It writes readings, records DTCs, and opens alerts that
can be decided from a single sample. Trips and sustained-condition alerts are
derived in SQL (see rollup.py) precisely because this process may be running in
up to six copies with no per-vehicle ordering guarantee.

Acknowledgement discipline: a message is acked only after its rows are
committed. A crash mid-batch means redelivery, and the unique index on
readings absorbs the duplicate — at-least-once delivery, effectively-once
storage.
"""

import asyncio
import json
import signal
import time

import nats
import pydantic
from nats.js.api import AckPolicy, ConsumerConfig
from prometheus_client import Counter, Gauge, Histogram, start_http_server
from psycopg_pool import AsyncConnectionPool

from app import alerts, rollup
from app.settings import settings
from fc_common import TelemetryBatch
from fc_common.logging import setup

log = setup("stream-processor")

ROWS = Counter("processor_rows_written_total", "Reading rows inserted")
BATCHES = Counter("processor_batches_total", "Batches processed", ["outcome"])
ALERTS = Counter("processor_alerts_opened_total", "Alerts opened", ["kind"])
DLQ = Counter(
    "processor_dlq_total",
    "Batches that could never be stored, by the error that condemned them",
    ["reason"],
)
BATCH_SECONDS = Histogram(
    "processor_batch_duration_seconds", "Wall time to process one fetched batch"
)
PENDING = Gauge(
    "processor_consumer_pending", "Messages pending on the durable consumer"
)
# B2 3a. The retry backlog, which this wave created: `max_ack_pending` is 2000
# and `max_deliver` is now 1000, so a database outage parks messages in a
# multi-hour redelivery queue that `num_pending` alone does not show — it
# counts what has never been delivered, not what is awaiting re-ack. Without
# this, a stuck consumer and a healthy one look identical on the dashboard.
ACK_PENDING = Gauge(
    "processor_consumer_ack_pending",
    "Messages delivered and awaiting ack on the durable consumer",
)

_shutdown = asyncio.Event()

# A-101. Error classification, and why it is an allowlist keyed on SQLSTATE.
#
# Every exception used to take one path — `msg.nak(delay=5)` — so a transient
# database error and a payload that can never be stored were indistinguishable,
# and with `max_deliver: 5` both were discarded about 25 seconds later with no
# record of what was lost. Two different failures need two different answers.
#
# Poison is the narrow, explicit set where the *bytes* are the problem: it goes
# to the DLQ and is terminated on the first delivery, because retrying cannot
# help and letting it expire against max_deliver is the silent loss.
#
# Everything else is treated as infrastructure and retried. That default is
# deliberately asymmetric — mistaking infra for poison destroys data, while
# mistaking poison for infra only costs redeliveries until the stream's 24 h
# max_age expires the message.
#
# SQLSTATE rather than exception class, for three reasons. It is the server's
# own classification rather than a driver's; it is testable with no psycopg
# installed, which is what lets tests/unit/test_processor_ack.py run in CI
# (which installs only fc_common and pytest); and it gets the two cases this
# finding turns on right by construction:
#
#   * a lost connection, a pool timeout and an admin shutdown carry no SQLSTATE
#     or a class-08/57 one, so they retry;
#   * `readings` not existing because the migrate Job has not finished yet is
#     42P01 `undefined_table` — a *ProgrammingError*, not an OperationalError.
#     An exception-class allowlist invites calling ProgrammingError poison,
#     which would discard the first telemetry of every cold start. It retries.
#
# SQLSTATE class 22, data exception: the value cannot be represented in its
# column — out of range, unparseable, bad datetime. Identical bytes will fail
# identically forever.
POISON_SQLSTATE_CLASSES = frozenset({"22"})

# Integrity violations that are a property of the payload rather than of
# concurrency. 23505 `unique_violation` is deliberately absent: the expected
# ones are absorbed by ON CONFLICT, so a surviving one is a race and retries.
POISON_SQLSTATES = frozenset(
    {
        "23502",  # not_null_violation
        "23503",  # foreign_key_violation — vehicle has no `vehicles` row (A-113)
        "23514",  # check_violation
    }
)

DLQ_ACTION = "dlq"
RETRY_ACTION = "retry"


class PoisonBatch(Exception):
    """Bytes that can never be stored, independent of any database state.

    Raised where the wire contract is checked, so the classifier does not have
    to know which validation library produced the failure.
    """


INSERT_READINGS = """
    INSERT INTO readings (ts, vehicle_id, metric, value)
    VALUES (%s, %s, %s, %s)
    ON CONFLICT (vehicle_id, metric, ts) DO NOTHING
"""

# A-108. The conflict target used to be the primary key
# (vehicle_id, code, first_seen) with `first_seen` bound to the newest timestamp
# *in the current batch* — a different value every batch — so the DO UPDATE was
# dead code and a single stored P0301 produced a new row every 2 s, about 2.1 M
# rows/day at 50 cars, each with first_seen = last_seen.
#
# Key on the open episode instead, via 004's partial unique index
# `dtc_events_open (vehicle_id, code) WHERE cleared_at IS NULL`. The `WHERE NOT
# EXISTS` guard covers the one case the episode target does not: a batch
# redelivered after rollup.CLEAR_STALE_DTC closed its episode would otherwise
# collide with the closed row on the primary key, which the ON CONFLICT clause
# no longer names. A concurrent duplicate can still slip between the probe and
# the insert, but that raises UniqueViolation, which is not poison, so the batch
# is retried and the probe suppresses it the second time — self-healing.
UPSERT_DTC = """
    INSERT INTO dtc_events (vehicle_id, code, first_seen, last_seen)
    SELECT %(vid)s, %(code)s, %(ts)s, %(ts)s
     WHERE NOT EXISTS (
         SELECT 1 FROM dtc_events d
          WHERE d.vehicle_id = %(vid)s
            AND d.code       = %(code)s
            AND d.first_seen = %(ts)s
     )
    ON CONFLICT (vehicle_id, code) WHERE cleared_at IS NULL DO UPDATE
        SET last_seen = GREATEST(dtc_events.last_seen, EXCLUDED.last_seen)
"""

# A-103. `alerts_one_open` keys on (vehicle_id, kind) with no severity, so the
# two alerts §6.3 defines per kind collapse into one row and DO NOTHING meant
# whichever opened first won. On a rising coolant ramp the sustained warn opens
# at >110 °C for 30 s, after which the single-sample critical at >120 °C was
# silently discarded — the critical overheat alert the product exists for could
# never fire for a slow thermostat failure.
#
# Escalate the open row in place rather than adding severity to the index: one
# open alert per (vehicle, kind) stays the invariant, and the operator sees the
# incident get worse instead of seeing a second row. The guard is symmetric, so
# a later warn can never downgrade an open critical.
#
# `RETURNING alert_id` is what makes the counter honest: a suppressed insert and
# a refused escalation both return no row, so `cur.rowcount` is non-zero exactly
# when the alerts table really changed. It used to count every attempt.
OPEN_ALERT = """
    INSERT INTO alerts (vehicle_id, kind, severity, opened_at, detail)
    VALUES (%s, %s, %s, %s, %s)
    ON CONFLICT (vehicle_id, kind) WHERE closed_at IS NULL DO UPDATE
        SET severity = EXCLUDED.severity,
            detail   = EXCLUDED.detail
      WHERE alerts.severity   = 'warn'
        AND EXCLUDED.severity = 'critical'
    RETURNING alert_id
"""


_SEVERITY_RANK = {"warn": 0, "critical": 1}


def _dedupe_alerts(opened: list[tuple]) -> list[tuple]:
    """At most one alert row per kind per batch.

    A-112. `alerts.evaluate` fires per reading, so a batch carrying `mil_on`
    returns a `dtc` alert for every 1 Hz sample — ten sequential round trips in
    a 10 s batch, every batch, against a 30 s `ack_wait`. OPEN_ALERT is an
    upsert keyed on (vehicle_id, kind), so nine of those ten were always
    no-ops that still cost a round trip and a speculative insertion.

    The survivor is the most severe, and the earliest among equals, so
    OPEN_ALERT still sees the critical that escalates an open warn and
    `opened_at` still marks when the condition began.
    """
    best: dict[str, tuple] = {}
    for alert in opened:
        kind, severity, ts = alert[1], alert[2], alert[3]
        current = best.get(kind)
        if current is None:
            best[kind] = alert
            continue
        rank, current_rank = (
            _SEVERITY_RANK.get(severity, 0),
            _SEVERITY_RANK.get(current[2], 0),
        )
        if rank > current_rank or (rank == current_rank and ts < current[3]):
            best[kind] = alert
    return list(best.values())


async def handle(pool: AsyncConnectionPool, payload: bytes) -> int:
    """Persist one telemetry batch. Returns the number of readings written."""
    try:
        batch = TelemetryBatch.model_validate_json(payload)
    except pydantic.ValidationError as exc:
        # Ingest validates this same model, so a batch that fails here either
        # reached NATS by another route or predates a tightening of the model.
        # Redelivery cannot change the bytes; condemn it so the DLQ keeps a
        # copy and the delivery budget stays available for real outages.
        raise PoisonBatch(f"payload failed validation: {exc.error_count()} error(s)") from exc

    rows = [(r.ts, batch.vehicle_id, r.metric, r.value) for r in batch.readings]
    opened: list[tuple] = []

    latest_ts = max(r.ts for r in batch.readings)
    for reading in batch.readings:
        hit = alerts.evaluate(reading)
        if hit:
            kind, severity, detail = hit
            opened.append((batch.vehicle_id, kind, severity, reading.ts, json.dumps(detail)))

    dtc_hit = alerts.from_dtcs(batch.dtcs)
    if dtc_hit:
        kind, severity, detail = dtc_hit
        opened.append((batch.vehicle_id, kind, severity, latest_ts, json.dumps(detail)))

    opened = _dedupe_alerts(opened)

    # Alerts the statement actually wrote, as opposed to attempted — see
    # OPEN_ALERT. Collected inside the transaction, counted after it commits.
    recorded: list[tuple] = []

    # One transaction per batch: either the whole batch is durable and we ack,
    # or nothing is and JetStream redelivers it.
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.executemany(INSERT_READINGS, rows)
            if batch.dtcs:
                # A-112. One round trip for the batch's codes, not one each.
                await cur.executemany(
                    UPSERT_DTC,
                    [
                        {"vid": batch.vehicle_id, "code": code, "ts": latest_ts}
                        for code in batch.dtcs
                    ],
                )
            for alert in opened:
                await cur.execute(OPEN_ALERT, alert)
                if cur.rowcount > 0:
                    recorded.append(alert)

    for alert in recorded:
        ALERTS.labels(kind=alert[1]).inc()
    ROWS.inc(len(rows))
    return len(rows)


def is_poison(exc: BaseException) -> bool:
    """True if these bytes can never be stored, whatever the database is doing."""
    if isinstance(exc, PoisonBatch):
        return True
    state = getattr(exc, "sqlstate", None)
    if not isinstance(state, str) or len(state) < 2:
        return False
    return state in POISON_SQLSTATES or state[:2] in POISON_SQLSTATE_CLASSES


def classify(exc: BaseException, attempt: int) -> tuple[str, float]:
    """The A-101 decision as a pure function: what to do with this failure, and
    how long to wait if the answer is "try again".

    Kept free of psycopg, nats and prometheus imports so the classification —
    the part of this service that decides whether telemetry survives — is unit
    testable in an environment with only fc_common installed.
    """
    if is_poison(exc):
        return (DLQ_ACTION, 0.0)
    return (RETRY_ACTION, _infra_backoff(attempt))


def _delivery_attempt(msg) -> int:
    """Which delivery this is, 1-based. 1 if the metadata is unreadable."""
    try:
        return int(msg.metadata.num_delivered)
    except Exception:
        return 1


def _infra_backoff(attempt: int) -> float:
    """1, 2, 4, 8 ... seconds, capped. Clamped so a long-lived message cannot
    compute an astronomical shift."""
    return min(settings.infra_backoff_max_seconds, float(2 ** min(max(attempt, 1) - 1, 16)))


async def _to_dlq(js, msg, reason: str) -> bool:
    """Publish a condemned payload to the DLQ. True once it is durably stored.

    Headers carry the context that was previously lost entirely: a
    `BATCHES{outcome="error"}` increment said nothing about which data went.
    """
    try:
        await js.publish(
            settings.dlq_subject,
            msg.data,
            headers={
                "Fc-Dlq-Reason": reason,
                "Fc-Origin-Subject": msg.subject or "",
                "Fc-Delivery": str(_delivery_attempt(msg)),
            },
        )
        return True
    except Exception as exc:
        log.error("dlq publish failed", exc_info=exc, extra={"reason": reason})
        return False


async def _reject(js, msg, exc: Exception) -> None:
    """A-101. Decide between "this can never work" and "try again later"."""
    reason = type(exc).__name__
    attempt = _delivery_attempt(msg)
    action, delay = classify(exc, attempt)
    detail = {"reason": reason, "delivery": attempt, "subject": msg.subject}

    if action == DLQ_ACTION:
        if await _to_dlq(js, msg, reason):
            DLQ.labels(reason=reason).inc()
            BATCHES.labels(outcome="poison").inc()
            log.error("batch condemned to dlq", exc_info=exc, extra=detail)
            await msg.term()
            return
        # Poison, but the DLQ would not take it. Terminating a batch we failed
        # to record anywhere is precisely the silent loss this finding is
        # about, so keep it on the stream and try the DLQ again next delivery.
        # It then retries on the infra schedule below, which is why `classify`
        # returns no delay for the DLQ case.
        DLQ.labels(reason="dlq_unavailable").inc()
        delay = _infra_backoff(attempt)

    BATCHES.labels(outcome="error").inc()
    log.error("batch failed, will retry", exc_info=exc, extra={**detail, "delay": delay})
    await msg.nak(delay=delay)


async def consume(pool: AsyncConnectionPool) -> None:
    nc = await nats.connect(
        settings.nats_url,
        name="stream-processor",
        max_reconnect_attempts=-1,
        reconnect_time_wait=1,
    )
    js = nc.jetstream()

    sub = await js.pull_subscribe(
        settings.subject_filter,
        durable=settings.durable_name,
        stream=settings.stream_name,
        config=ConsumerConfig(
            durable_name=settings.durable_name,
            ack_policy=AckPolicy.EXPLICIT,
            ack_wait=settings.ack_wait_seconds,
            max_ack_pending=settings.max_ack_pending,
            max_deliver=settings.max_deliver,
        ),
    )
    log.info("consuming", extra={"durable": settings.durable_name})

    while not _shutdown.is_set():
        try:
            msgs = await sub.fetch(
                settings.fetch_batch, timeout=settings.fetch_timeout_seconds
            )
        except (asyncio.TimeoutError, nats.errors.TimeoutError):
            # No traffic. Still refresh the lag gauge so the KEDA signal and
            # the Grafana panel stay live on an idle fleet.
            await _publish_lag(sub)
            continue

        with BATCH_SECONDS.time():
            # A-112. The ack deadline of every message in this fetch started
            # when the fetch returned, not when we reach it, so a serial loop
            # over 100 messages can let the tail expire and be redelivered
            # while this replica is still processing it. Refresh the remainder
            # once the loop has been running for half the ack window.
            refresh_after = settings.ack_wait_seconds / 2
            marker = time.monotonic()

            for index, msg in enumerate(msgs):
                if time.monotonic() - marker > refresh_after:
                    await _extend_ack_deadlines(msgs[index:])
                    marker = time.monotonic()

                try:
                    await handle(pool, msg.data)
                except Exception as exc:
                    await _reject(js, msg, exc)
                else:
                    await msg.ack()
                    BATCHES.labels(outcome="ok").inc()

        await _publish_lag(sub)

    await nc.drain()


async def _extend_ack_deadlines(pending) -> None:
    """Tell JetStream we are still working on these.

    Best-effort: a failure here means the old behaviour (possible redelivery),
    never a lost message, so it must not escape into the consume loop. One
    message failing to extend says nothing about the rest of the fetch, so
    continue rather than abandoning the messages behind it.
    """
    for msg in pending:
        try:
            await msg.in_progress()
        except Exception:  # pragma: no cover - a hiccup here is not fatal
            continue


async def _publish_lag(sub) -> None:
    """Mirror the consumer's pending count — the same number KEDA scales on."""
    try:
        info = await sub.consumer_info()
        PENDING.set(info.num_pending)
        ACK_PENDING.set(info.num_ack_pending)
    except Exception:
        pass


async def _wait_for_database(pool: AsyncConnectionPool) -> bool:
    """Open the pool, retrying with backoff until it works or we are shut down.

    A-128/A-210. This used to be `await pool.open(wait=True, timeout=60)`,
    which raises `PoolTimeout` and kills the process if TimescaleDB is not
    reachable within 60 s. Every ordinary cold start can exceed that — the
    database pod still pulling its 400 MB image, the migrate Job not finished,
    a node drain, a PVC remount — and the result is a CrashLoopBackOff whose
    own backoff then *delays* the recovery it is waiting for, while the restart
    count makes a healthy first boot look like a broken deployment.

    Nothing in a manifest fixes this. An initContainer polling `pg_isready`
    needs a psql binary, which means pulling the timescaledb image into this
    pod purely in order to wait — and that image pull is the very thing being
    waited on, so the mitigation widens the window it is covering. Raising the
    timeout to 120 is the same defect with a different constant. A-206 set the
    precedent in fleet-api: retry in the process, and let the readiness signal
    carry the truth.

    Returns False only if shutdown was requested while waiting, so SIGTERM
    during a long outage is still a clean exit rather than a hang.
    """
    await pool.open(wait=False)

    attempt = 0
    while not _shutdown.is_set():
        attempt += 1
        try:
            await pool.wait(timeout=settings.db_connect_timeout_seconds)
        except Exception as exc:
            delay = _infra_backoff(attempt)
            log.warning(
                "database not ready, retrying",
                exc_info=exc,
                extra={"attempt": attempt, "delay": delay},
            )
            try:
                await asyncio.wait_for(_shutdown.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass
        else:
            log.info("database ready", extra={"attempt": attempt})
            return True

    log.info("shutting down before the database became ready")
    return False


async def main() -> None:
    start_http_server(settings.metrics_port)

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown.set)

    pool = AsyncConnectionPool(
        settings.db_dsn,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        open=False,
    )
    if not await _wait_for_database(pool):
        await pool.close()
        return

    try:
        await asyncio.gather(
            consume(pool),
            rollup.run(pool, _shutdown),
        )
    finally:
        await pool.close()


if __name__ == "__main__":
    asyncio.run(main())
