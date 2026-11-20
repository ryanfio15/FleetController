"""The telemetry wire contract, shared by sim, ingest and processor.

One definition, imported by every service, so a schema change cannot silently
desynchronise the producer from the consumer.
"""

import re
from datetime import datetime, timedelta, timezone

from pydantic import BaseModel, ConfigDict, Field, field_validator

from fc_common.obd import METRICS, in_range

# The 413 threshold from the API contract. Deliberately NOT enforced as a
# pydantic `max_length` below: an over-long batch must produce 413, whereas a
# model validation failure produces 400. Ingest checks the count first.
MAX_READINGS_PER_BATCH = 500

# P0301, C1234, B0001, U0100 — SAE J2012 diagnostic trouble codes.
DTC_PATTERN = re.compile(r"^[PCBU][0-3][0-9A-F]{3}$")

# Unlike MAX_READINGS_PER_BATCH this *is* a model constraint, because there is
# no 413 contract row for trouble codes and no reason to invent one. Uncapped,
# a batch with one valid reading could carry ~14,000 valid codes: it passes the
# readings cap, passes every validator, stays under NATS' 1 MiB payload, and is
# published. The processor then runs one serial UPSERT per code inside a single
# transaction, which blows `ack_wait` (30 s) so the message is redelivered
# while the first attempt still holds a pool connection — multiplying the load
# across replicas until `max_deliver` drops the batch. Mode 03 returns a
# handful of codes; 64 is already generous.
MAX_DTCS_PER_BATCH = 64

# How far out of date a reading may be and still be stored. The past bound
# matches the 7-day retention policy — anything older is dropped on arrival
# anyway, and `ts` is the hypertable partition key, so a device with a wrong
# clock would otherwise mint one chunk per distinct day it reports. The future
# bound allows for clock skew and nothing more: far-future rows are never
# compressed and never dropped (both policies are age-based), fall outside the
# continuous aggregate's window, and defeat the (vehicle_id, metric, ts)
# idempotency key on re-send. Both bounds are generous against the sim's
# 30-minute store-and-forward horizon.
TS_MAX_AGE = timedelta(days=7)
TS_MAX_SKEW = timedelta(minutes=5)

# `batch_id` is interpolated into a NATS publish header (`Nats-Msg-Id`), and the
# HPUB header block is a CRLF-delimited `Key: Value` list, so an unconstrained
# value can inject further headers — `Nats-Expected-Last-Sequence` to force a
# permanent publish rejection, or `Nats-Rollup: all` to purge the stream.
# Accepts both the plan's ULID and the sim's `uuid.uuid4().hex`.
BATCH_ID_PATTERN = r"^[A-Za-z0-9_-]+$"

# `vehicle_id` is interpolated into the NATS *subject*, and the PUB/HPUB
# protocol line is space-delimited: a value containing a space shifts the
# argument list so the message lands on a different subject (still matching the
# stream's `TELEMETRY.*` filter, so it is stored under another vehicle's
# subject), and CRLF injects a whole protocol command.
#
# `.` is excluded even though it is a legal DN character, because it is the
# NATS subject *token separator*: `sim.car.0` publishes to
# `TELEMETRY.sim.car.0`, which has four tokens and so does **not** match the
# stream's single-token `TELEMETRY.*` filter. The publish then fails, ingest
# answers 503, and the device retries the same batch forever — the poison-pill
# livelock, reached through a character that merely looks harmless. Nothing
# legitimate needs it: every producer in the repo mints `sim-car-N`.
#
# Tighten further to `^sim-car-(0|[1-9][0-9]*)$` once the
# `pod name == CN == vehicle_id` invariant has the only producer.
VEHICLE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]*$"


class Reading(BaseModel):
    """A single decoded PID sample at a point in time."""

    model_config = ConfigDict(extra="forbid")

    ts: datetime
    metric: str
    value: float

    @field_validator("ts")
    @classmethod
    def _tz_aware(cls, v: datetime) -> datetime:
        # Naive timestamps are ambiguous once they reach a TIMESTAMPTZ column.
        # Assume UTC rather than rejecting, so a sloppy device still reports.
        return v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v

    @field_validator("ts")
    @classmethod
    def _bounded(cls, v: datetime) -> datetime:
        # A wrong device clock is the most common real-world embedded defect,
        # and `ts` is the partition key — see TS_MAX_AGE above for the cost.
        v = v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v
        now = datetime.now(timezone.utc)
        if not (now - TS_MAX_AGE <= v <= now + TS_MAX_SKEW):
            raise ValueError(f"ts {v.isoformat()} outside the acceptable window")
        return v

    @field_validator("metric")
    @classmethod
    def _known_metric(cls, v: str) -> str:
        if v not in METRICS:
            raise ValueError(f"unknown metric {v!r}")
        return v

    @field_validator("value")
    @classmethod
    def _plausible_value(cls, v: float, info) -> float:
        metric = info.data.get("metric")
        # If `metric` itself failed validation it is absent here; nothing to
        # check the value against, and the metric error is already reported.
        if metric and not in_range(metric, v):
            spec = METRICS[metric]
            raise ValueError(
                f"{metric}={v} outside J1979 range [{spec.lo}, {spec.hi}] {spec.unit}"
            )
        return v


class TelemetryBatch(BaseModel):
    """The body of POST /v1/telemetry.

    `vehicle_id` is present so the device can state who it believes it is, but
    ingest treats it as a *claim to be checked* against the client certificate
    CN, never as the identity itself (TECHNICAL_PLAN §6.1 step 3).
    """

    model_config = ConfigDict(extra="forbid")

    batch_id: str = Field(min_length=8, max_length=64, pattern=BATCH_ID_PATTERN)
    vehicle_id: str = Field(min_length=1, max_length=64, pattern=VEHICLE_ID_PATTERN)
    readings: list[Reading] = Field(min_length=1)
    dtcs: list[str] = Field(default_factory=list, max_length=MAX_DTCS_PER_BATCH)

    @field_validator("dtcs")
    @classmethod
    def _valid_dtcs(cls, v: list[str]) -> list[str]:
        for code in v:
            if not DTC_PATTERN.match(code):
                raise ValueError(f"malformed DTC {code!r}")
        return v
