"""Contract validation tests.

These encode the rows of the API contract table that can be checked without a
running stack. The integration counterparts (403 on cert mismatch, 413, 503)
arrive in P2 alongside Envoy.
"""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from fc_common import Reading, TelemetryBatch
from fc_common.models import MAX_DTCS_PER_BATCH
from fc_common.obd import METRICS, in_range


def ts(**delta) -> str:
    """A timestamp relative to now.

    `Reading.ts` is bounded to a sliding window (7 days past, 5 minutes
    future), so a hardcoded literal here would be a test that passes until it
    silently ages out of range.
    """
    return (datetime.now(timezone.utc) + timedelta(**delta)).isoformat()


def batch(**overrides) -> dict:
    body = {
        "batch_id": "0123456789abcdef",
        "vehicle_id": "sim-car-0",
        "readings": [{"ts": ts(), "metric": "rpm", "value": 1840}],
        "dtcs": [],
    }
    body.update(overrides)
    return body


def test_valid_batch_parses():
    parsed = TelemetryBatch.model_validate(batch())
    assert parsed.vehicle_id == "sim-car-0"
    assert parsed.readings[0].metric == "rpm"


def test_unknown_metric_rejected():
    with pytest.raises(ValidationError, match="unknown metric"):
        TelemetryBatch.model_validate(
            batch(readings=[{"ts": ts(), "metric": "warp_core", "value": 1}])
        )


def test_value_outside_j1979_range_rejected():
    # The §8.1 case: one impossible reading must reject the whole batch.
    with pytest.raises(ValidationError, match="outside J1979 range"):
        TelemetryBatch.model_validate(
            batch(readings=[
                {"ts": ts(seconds=-2), "metric": "coolant_temp", "value": 20},
                {"ts": ts(seconds=-1), "metric": "coolant_temp", "value": 9999},
            ])
        )


def test_naive_timestamp_assumed_utc():
    naive = datetime.now(timezone.utc).replace(tzinfo=None).isoformat()
    reading = Reading(ts=naive, metric="speed", value=50)
    assert reading.ts.tzinfo is not None
    assert reading.ts.utcoffset().total_seconds() == 0


def test_extra_fields_rejected():
    # extra="forbid" stops a device from smuggling unvalidated fields through.
    with pytest.raises(ValidationError):
        TelemetryBatch.model_validate(batch(injected="surprise"))


def test_empty_batch_rejected():
    with pytest.raises(ValidationError):
        TelemetryBatch.model_validate(batch(readings=[]))


def test_malformed_dtc_rejected():
    with pytest.raises(ValidationError, match="malformed DTC"):
        TelemetryBatch.model_validate(batch(dtcs=["NOTACODE"]))


@pytest.mark.parametrize("code", ["P0301", "C1234", "B0001", "U0100"])
def test_well_formed_dtcs_accepted(code):
    assert TelemetryBatch.model_validate(batch(dtcs=[code])).dtcs == [code]


def test_too_many_dtcs_rejected():
    """One valid reading plus thousands of valid codes passed everything.

    `readings` is capped by ingest and `dtcs` was capped by nothing, so the
    batch stayed under NATS' 1 MiB payload and got published — then the
    processor ran one serial UPSERT per code in a single transaction, blew
    ack_wait, and had the batch redelivered on top of itself.
    """
    with pytest.raises(ValidationError):
        TelemetryBatch.model_validate(batch(dtcs=["P0301"] * 10000))


def test_the_dtc_cap_is_not_narrower_than_a_real_fault_cascade():
    """Mode 03 returns a handful; the cap must not reject a plausible batch."""
    assert len(TelemetryBatch.model_validate(
        batch(dtcs=["P0301"] * MAX_DTCS_PER_BATCH)
    ).dtcs) == MAX_DTCS_PER_BATCH


def test_oversized_batch_is_not_a_model_error():
    """501 readings must reach ingest so it can answer 413, not 400.

    If a max_length ever gets added to the model this test fails, which is the
    point: the size cap belongs to ingest, not to the schema.
    """
    big = [{"ts": ts(), "metric": "rpm", "value": 1000} for _ in range(501)]
    assert len(TelemetryBatch.model_validate(batch(readings=big)).readings) == 501


@pytest.mark.parametrize("metric,spec", METRICS.items())
def test_range_bounds_are_inclusive(metric, spec):
    assert in_range(metric, spec.lo)
    assert in_range(metric, spec.hi)
    assert not in_range(metric, spec.hi + 1)


# --------------------------------------------------------- injection charsets --
# `batch_id` becomes a NATS publish header value and `vehicle_id` becomes the
# NATS subject. The HPUB header block is a CRLF-delimited `Key: Value` list and
# the PUB/HPUB command line is space-delimited, so without a charset constraint
# both fields are protocol-injection vectors into the broker. Length alone was
# never enough. nats-py's serializer applies `value.strip()`, which removes
# leading and trailing CRLF but not embedded CRLF.


@pytest.mark.parametrize(
    "batch_id",
    [
        # The one that purges the whole TELEMETRY stream given a server with
        # allow_rollup_hdrs enabled.
        "AAAAAAAA\r\nNats-Rollup: all",
        # Forces a permanent publish rejection -> a self-inflicted 503 loop.
        "AAAAAAAA\r\nNats-Expected-Last-Sequence: 1",
        "AAAAAAAA\nX-Injected: 1",
        "AAAAAAAA: oops",
        "AAAAAAAA with spaces",
        "AAAAAAAA\x00",
        # Trailing CRLF only. nats-py's `value.strip()` would neutralise this
        # one, so it is not an injection by itself — it is here because
        # Python's `re` treats `$` as "end, or just before a trailing newline"
        # while pydantic's default rust-regex engine does not. This case fails
        # if anyone ever sets `regex_engine="python-re"`, which would silently
        # reopen the trailing-newline half of the charset.
        "AAAAAAAA\n",
        "AAAAAAAA\r\n",
    ],
)
def test_batch_id_rejects_protocol_characters(batch_id):
    with pytest.raises(ValidationError):
        TelemetryBatch.model_validate(batch(batch_id=batch_id))


@pytest.mark.parametrize(
    "batch_id",
    ["0123456789abcdef", "01JBQ8X7PZ4K2M9VN3T5R6Y7AB", "a-b_c-d_1"],
)
def test_batch_id_accepts_ulid_and_uuid_hex(batch_id):
    # The plan specifies a ULID; the sim actually sends uuid4().hex. Both must
    # keep working, so the pattern cannot be narrower than this.
    assert TelemetryBatch.model_validate(batch(batch_id=batch_id)).batch_id == batch_id


@pytest.mark.parametrize(
    "vehicle_id",
    [
        # A space shifts the PUB argument list: the message lands on
        # TELEMETRY.a, which still matches the stream's TELEMETRY.* filter and
        # is therefore stored under another vehicle's subject.
        "a b",
        "sim-car-0 reply-to",
        # CRLF injects a complete NATS protocol command.
        "sim-car-0\r\nPUB TELEMETRY.other 0\r\n\r\n",
        # Trailing newline only — see the batch_id note above; this pins the
        # rust-regex `$` semantics pydantic uses by default.
        "sim-car-0\n",
        # Subject wildcards. `*` and `>` would turn the publish subject into a
        # wildcard, which JetStream rejects outright.
        "sim-car-*",
        "sim-car->",
        # The subject token separator. `sim.car.0` publishes to
        # TELEMETRY.sim.car.0 — four tokens, which does NOT match the stream's
        # single-token TELEMETRY.* filter, so the publish fails, ingest answers
        # 503 and the device retries the same batch forever. A legal DN
        # character that is a protocol metacharacter here.
        "sim.car.0.extra",
        "a.b_c-d",
        "..",
        "",
        "-leading-dash",
    ],
)
def test_vehicle_id_rejects_subject_metacharacters(vehicle_id):
    with pytest.raises(ValidationError):
        TelemetryBatch.model_validate(batch(vehicle_id=vehicle_id))


@pytest.mark.parametrize("vehicle_id", ["sim-car-0", "sim-car-49", "A0", "a_b-c"])
def test_vehicle_id_accepts_the_real_fleet(vehicle_id):
    parsed = TelemetryBatch.model_validate(batch(vehicle_id=vehicle_id))
    assert parsed.vehicle_id == vehicle_id


# ------------------------------------------------------------------ ts bounds --
# `ts` is the hypertable partition key with a 1-day chunk interval. A device
# with a wrong clock mints one chunk per distinct day it reports; far-future
# rows are never compressed and never dropped (both policies are age-based) and
# fall outside the continuous aggregate's window; and because (vehicle_id,
# metric, ts) is the idempotency key, a drifted ts defeats readings_pk.


@pytest.mark.parametrize(
    "when",
    [
        {"days": 365 * 73},  # the 2099 device
        {"days": -365 * 56},  # the 1970 device
        # The two bounds are asymmetric on purpose: 7 days into the past
        # (the retention horizon) and 5 minutes into the future (clock skew
        # only). Anything older or newer than those is rejected.
        {"days": -7, "minutes": -1},
        {"minutes": 6},
        {"days": 8},
    ],
)
def test_ts_outside_the_window_rejected(when):
    with pytest.raises(ValidationError, match="outside the acceptable window"):
        TelemetryBatch.model_validate(
            batch(readings=[{"ts": ts(**when), "metric": "rpm", "value": 1000}])
        )


@pytest.mark.parametrize(
    "when",
    [
        {"seconds": 0},
        {"minutes": 4},  # clock skew, inside the 5-minute future allowance
        {"days": -6, "hours": -23},  # inside the 7-day retention window
        {"minutes": -30},  # the sim's store-and-forward horizon
        {"hours": -1},  # a backfilled batch after a long 503 stretch
    ],
)
def test_ts_inside_the_window_accepted(when):
    parsed = TelemetryBatch.model_validate(
        batch(readings=[{"ts": ts(**when), "metric": "rpm", "value": 1000}])
    )
    assert parsed.readings[0].ts.tzinfo is not None
