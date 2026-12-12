"""What the stream-processor does with a batch it could not store.

This is the test A-101 asks for, and the finding is the pipeline's one CRITICAL:
every failure used to take a single path — `msg.nak(delay=5)` — so a transient
database error and a payload that can never be stored were indistinguishable.
With `max_deliver: 5` at a flat 5 s delay that gave any batch about 25 seconds
of retry budget, after which JetStream stopped delivering it forever. A
TimescaleDB pod restart, or a cold start where the migrate Job has not finished
and `readings` does not exist yet, both exceed 25 seconds. The §9 SLO is "zero
data loss across any single-pod restart".

No database and no broker here: the decision is a pure function of the error
and the delivery count, which is the whole reason it was extracted as one.
See processor_stubs.py for why the imports need help.
"""

import asyncio
import json
from datetime import datetime, timezone

import pytest
from processor_stubs import import_processor

main = import_processor("app.main")
settings = main.settings


class FakeDbError(Exception):
    """Stands in for a psycopg error. Only `.sqlstate` is consulted."""

    def __init__(self, sqlstate=None, message="db said no"):
        super().__init__(message)
        self.sqlstate = sqlstate


# --------------------------------------------------------------- the classifier


@pytest.mark.parametrize(
    "exc, why",
    [
        (FakeDbError(None), "a dropped connection or a pool timeout has no SQLSTATE"),
        (FakeDbError("08006"), "connection_failure"),
        (FakeDbError("57P01"), "admin_shutdown — the pod was drained"),
        (FakeDbError("53300"), "too_many_connections"),
        (FakeDbError("42P01"), "undefined_table — the migrate Job has not finished"),
        (FakeDbError("23505"), "unique_violation — a race, not a property of the payload"),
        (FakeDbError("40001"), "serialization_failure"),
        (TimeoutError(), "a bare timeout carries no SQLSTATE at all"),
    ],
)
def test_infra_errors_are_retried_and_never_discarded(exc, why):
    """None of these are the payload's fault, so none may cost us the data.

    42P01 is the case that forces SQLSTATE classification rather than an
    exception-class allowlist: in psycopg it is a ProgrammingError, not an
    OperationalError, so "retry OperationalError, discard the rest" would throw
    away the first telemetry of every cold start.
    """
    action, delay = main.classify(exc, attempt=1)
    assert action == main.RETRY_ACTION, why
    assert delay > 0


@pytest.mark.parametrize(
    "sqlstate, why",
    [
        ("23503", "foreign_key_violation — the vehicle has no `vehicles` row (A-113)"),
        ("23502", "not_null_violation"),
        ("23514", "check_violation"),
        ("22003", "numeric_value_out_of_range"),
        ("22007", "invalid_datetime_format"),
        ("22P02", "invalid_text_representation"),
    ],
)
def test_poison_is_terminated_to_the_dlq_not_retried(sqlstate, why):
    """These bytes will fail identically forever. Retrying them burns the
    budget a real outage needs, and expiring them against max_deliver is the
    silent loss: no record of which vehicle's data went."""
    action, _ = main.classify(FakeDbError(sqlstate), attempt=1)
    assert action == main.DLQ_ACTION, why


def test_an_unrecognised_error_is_retried_rather_than_discarded():
    """The asymmetry is the point. Mistaking infra for poison destroys data;
    mistaking poison for infra costs redeliveries until max_age expires it."""
    assert main.classify(RuntimeError("something new"), 1)[0] == main.RETRY_ACTION


# ------------------------------------------------------------- the retry budget


def test_the_infra_retry_budget_outlasts_a_pod_restart():
    """The finding's arithmetic, asserted. 1 delivery + 4 redeliveries at a
    flat 5 s is 20-25 s, which is shorter than any TimescaleDB reschedule."""
    assert settings.max_deliver >= 1000

    budget = sum(main._infra_backoff(n) for n in range(1, settings.max_deliver + 1))
    assert budget > 3600, "a pod restart, an image pull and a PVC remount all fit in an hour"


def test_the_backoff_doubles_and_is_capped():
    assert [main._infra_backoff(n) for n in (1, 2, 3, 4)] == [1.0, 2.0, 4.0, 8.0]
    assert main._infra_backoff(50) == settings.infra_backoff_max_seconds
    # A message alive for hours must not compute an astronomical shift.
    assert main._infra_backoff(10**6) == settings.infra_backoff_max_seconds


def test_the_dlq_subject_matches_the_stream_ingest_declares():
    """ingest-api declares TELEMETRY_DLQ (§6.2); the processor only publishes.
    The two settings carry different env prefixes, so they are asserted equal
    here rather than assumed."""
    assert settings.dlq_subject == "TELEMETRY_DLQ"


# ------------------------------------------------------- the acknowledgement


class FakeMsg:
    def __init__(self, data=b"{}", subject="TELEMETRY.sim-car-1", num_delivered=1):
        self.data = data
        self.subject = subject
        self.metadata = type("Meta", (), {"num_delivered": num_delivered})()
        self.acked = self.termed = False
        self.naks: list[float] = []

    async def ack(self):
        self.acked = True

    async def term(self):
        self.termed = True

    async def nak(self, delay=None):
        self.naks.append(delay)


class FakeJs:
    def __init__(self, fail=False):
        self.fail = fail
        self.published: list[tuple] = []

    async def publish(self, subject, payload, headers=None):
        if self.fail:
            raise ConnectionError("no responders for TELEMETRY_DLQ")
        self.published.append((subject, payload, headers))


def test_poison_reaches_the_dlq_before_the_message_is_terminated():
    js, msg = FakeJs(), FakeMsg(data=b'{"corrupt":true}')
    asyncio.run(main._reject(js, msg, FakeDbError("23503")))

    assert [s for s, _, _ in js.published] == [settings.dlq_subject]
    subject, payload, headers = js.published[0]
    assert payload == b'{"corrupt":true}', "the raw payload is the record of what was lost"
    assert headers["Fc-Dlq-Reason"] == "FakeDbError"
    assert headers["Fc-Origin-Subject"] == "TELEMETRY.sim-car-1"

    assert msg.termed is True, "poison must not be redelivered"
    assert msg.naks == []


def test_poison_stays_on_the_stream_when_the_dlq_will_not_take_it():
    """The data-safety invariant. Terminating a batch we failed to record
    anywhere is exactly the silent loss A-101 is about, so an unreachable DLQ
    must downgrade to a retry rather than to a discard."""
    js, msg = FakeJs(fail=True), FakeMsg()
    asyncio.run(main._reject(js, msg, FakeDbError("23503")))

    assert msg.termed is False
    assert msg.naks and msg.naks[0] > 0
    assert main.DLQ.total(reason="dlq_unavailable") >= 1


def test_an_infra_failure_naks_with_backoff_and_never_terminates():
    js, msg = FakeJs(), FakeMsg(num_delivered=3)
    asyncio.run(main._reject(js, msg, FakeDbError(None)))

    assert js.published == [], "an outage is not a dead letter"
    assert msg.termed is False
    assert msg.naks == [main._infra_backoff(3)]


def test_a_malformed_payload_is_condemned_where_the_contract_is_checked():
    """handle() turns a wire-contract failure into PoisonBatch so the
    classifier does not have to know which validation library raised."""
    with pytest.raises(main.PoisonBatch):
        asyncio.run(main.handle(FakePool(), b"not json at all"))
    assert main.is_poison(main.PoisonBatch("x")) is True


# ------------------------------------------------- A-103: counting real inserts


class FakeCursor:
    def __init__(self, alert_rowcounts=()):
        self.executed: list[tuple] = []
        self._alert_rowcounts = list(alert_rowcounts)
        self.rowcount = -1

    async def executemany(self, sql, rows):
        rows = list(rows)
        self.executed.append(("executemany", sql, rows))
        self.rowcount = len(rows)

    async def execute(self, sql, params=None):
        self.executed.append(("execute", sql, params))
        if "INTO alerts" in sql:
            self.rowcount = self._alert_rowcounts.pop(0) if self._alert_rowcounts else 1
        else:
            self.rowcount = 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakeConn:
    def __init__(self, cursor):
        self._cursor = cursor

    def cursor(self):
        return self._cursor

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class FakePool:
    def __init__(self, cursor=None):
        self.cursor = cursor if cursor is not None else FakeCursor()

    def connection(self):
        return FakeConn(self.cursor)


def _payload(metrics, dtcs=(), vehicle="sim-car-1"):
    now = datetime.now(timezone.utc).isoformat()
    return json.dumps(
        {
            "batch_id": "testbatch01",
            "vehicle_id": vehicle,
            "readings": [{"ts": now, "metric": m, "value": v} for m, v in metrics],
            "dtcs": list(dtcs),
        }
    ).encode()


def test_only_alerts_the_database_accepted_are_counted():
    """A-103's second half. `processor_alerts_opened_total` incremented for
    every *attempt*, including the ones `alerts_one_open` suppressed, so at
    1 Hz a single stuck alert inflated the counter forever.

    rowcount 0 is what OPEN_ALERT returns when the insert conflicts and the
    escalation guard refuses — the alerts table did not change, so nothing is
    counted."""
    before = main.ALERTS.total(kind="overheat")

    cur = FakeCursor(alert_rowcounts=[0])
    asyncio.run(main.handle(FakePool(cur), _payload([("coolant_temp", 125.0)])))
    assert main.ALERTS.total(kind="overheat") == before, "suppressed insert must not count"

    cur = FakeCursor(alert_rowcounts=[1])
    asyncio.run(main.handle(FakePool(cur), _payload([("coolant_temp", 125.0)])))
    assert main.ALERTS.total(kind="overheat") == before + 1


def test_the_alert_statement_escalates_rather_than_discarding_a_critical():
    """The structural half, so the SQL cannot regress to DO NOTHING without a
    failure here. The behavioural half needs a database — see
    test_rollup_sql.py and the verification recorded in the review."""
    sql = main.OPEN_ALERT
    assert "DO UPDATE" in sql, "DO NOTHING silently discarded every critical overheat"
    assert "alerts.severity   = 'warn'" in sql.replace("  ", "  ")
    assert "EXCLUDED.severity = 'critical'" in sql
    assert "RETURNING alert_id" in sql, "the counter reads cur.rowcount from this"


def test_the_database_dsn_is_required(monkeypatch):
    """A-210. It used to default to
    `postgresql://fleet:devpassword@timescaledb:5432/fleet`, which the
    least-privilege split turned from untidy into dangerous: a manifest that
    forgets `PROCESSOR_DB_DSN` would silently connect as the superuser and
    table owner — handing the component downstream of untrusted device input
    DROP and TRUNCATE on every table — and *work*, so nothing would draw
    attention to it."""
    import pydantic

    monkeypatch.delenv("PROCESSOR_DB_DSN", raising=False)
    with pytest.raises(pydantic.ValidationError):
        type(settings)()


class FlakyPool:
    """A pool that is unreachable for the first `failures` attempts."""

    def __init__(self, failures):
        self.failures = failures
        self.waits = 0
        self.opened_without_waiting = None

    async def open(self, wait=True, timeout=None):
        self.opened_without_waiting = wait is False

    async def wait(self, timeout=None):
        self.waits += 1
        if self.waits <= self.failures:
            raise TimeoutError("pool is still empty")


def test_a_database_that_is_not_ready_yet_is_waited_for_not_fatal(monkeypatch):
    """A-128. `pool.open(wait=True, timeout=60)` raised and killed the process
    if TimescaleDB was not reachable in 60 s, so an ordinary cold start — the
    database pod still pulling its image, or the migrate Job unfinished —
    became a CrashLoopBackOff whose own backoff delayed the recovery it was
    waiting for, while the restart count made a healthy first boot look like a
    broken deployment.

    A manifest cannot fix this: an initContainer polling `pg_isready` needs a
    psql binary, so it would pull the timescaledb image into this pod purely to
    wait — and that pull is the thing being waited on."""
    monkeypatch.setattr(main, "_infra_backoff", lambda attempt: 0.001)
    pool = FlakyPool(failures=4)

    assert asyncio.run(main._wait_for_database(pool)) is True
    assert pool.waits == 5, "it must keep retrying, not give up after one timeout"
    assert pool.opened_without_waiting is True, (
        "open(wait=False) first, so the retry loop owns the waiting"
    )


def test_waiting_for_the_database_still_honours_shutdown(monkeypatch):
    """A SIGTERM during a long outage must be a clean exit, not a hang."""
    monkeypatch.setattr(main, "_infra_backoff", lambda attempt: 0.001)
    main._shutdown.set()
    try:
        assert asyncio.run(main._wait_for_database(FlakyPool(failures=10**6))) is False
    finally:
        main._shutdown.clear()


def test_the_dtc_upsert_keys_on_the_open_episode():
    """A-108. The conflict target was the primary key, whose `first_seen` was
    bound to the newest timestamp in the current batch — a different value
    every batch, so the DO UPDATE was dead code and one stored P0301 produced
    ~2.1 M rows/day at 50 cars."""
    sql = main.UPSERT_DTC
    assert "ON CONFLICT (vehicle_id, code) WHERE cleared_at IS NULL" in sql
    assert "vehicle_id, code, first_seen" not in sql.split("ON CONFLICT")[1]
