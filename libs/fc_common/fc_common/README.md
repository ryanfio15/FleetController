# `libs/fc_common/fc_common/` — the shared modules

Four small Python modules that every service depends on. Together they define
what a telemetry reading *is*, what values are physically possible, and how logs
are formatted.

Parent: [`libs/fc_common/README.md`](../README.md)

---

## The modules

| File | Lines | What it does |
|---|---|---|
| `__init__.py` | 4 | Re-exports the four public names so callers need not know the module layout |
| `models.py` | 140 | The telemetry wire contract — the request body of `POST /v1/telemetry`, with every validation rule |
| `obd.py` | 62 | The OBD-II metrics the system understands, their real SAE J1979 ranges, and the normal operating envelopes |
| `logging.py` | 83 | Structured JSON logging setup, shared so every service's logs have identical field names |

---

## `obd.py` — what the system can measure

OBD-II (On-Board Diagnostics, version 2) exposes values identified by a **PID**
(Parameter ID). This module lists the ten that FleetController reads.

### The metrics

| Metric | PID | Unit | Legal range | Meaning |
|---|---|---|---|---|
| `engine_load` | `0x04` | % | 0 – 100 | Calculated engine load |
| `coolant_temp` | `0x05` | °C | −40 – 215 | Engine coolant temperature |
| `rpm` | `0x0C` | rpm | 0 – 16383.75 | Engine speed |
| `speed` | `0x0D` | km/h | 0 – 255 | Vehicle speed |
| `intake_temp` | `0x0F` | °C | −40 – 215 | Intake air temperature |
| `throttle_pos` | `0x11` | % | 0 – 100 | Throttle position |
| `fuel_level` | `0x2F` | % | 0 – 100 | Fuel tank level input |
| `module_voltage` | `0x42` | V | 0 – 65.535 | Control module voltage |
| `mil_on` | `0x01` | bool | 0 – 1 | Malfunction indicator lamp — the "check engine" light |
| `dtc_count` | `0x01` | count | 0 – 255 | Number of stored trouble codes |

**The ranges are the real limits defined by SAE J1979, not invented sanity
bounds.** That matters more than it sounds: keeping to genuine PIDs with genuine
ranges means that swapping the simulator for a real ELM327 or socketCAN reader
later is a change of *data source*, not a change of *schema*. The odd-looking
upper bounds (`16383.75`, `65.535`) are what the standard's encoding actually
permits.

### The operating envelopes

Also defined here, and used by both the simulator and the processor's alert
rules, so that "what counts as too hot" has one definition:

| Constant | Value | Used for |
|---|---|---|
| `COOLANT_NORMAL_C` | 95.0 | Normal running temperature |
| `COOLANT_WARN_C` | 110.0 | Warning threshold |
| `COOLANT_CRITICAL_C` | 120.0 | Critical threshold |
| `BATTERY_RESTING_V` | 12.6 | Healthy battery, engine off |
| `BATTERY_WEAK_RESTING_V` | 12.2 | Weak battery, engine off |
| `BATTERY_CHARGING_V` | 14.0 | Healthy charging voltage |
| `BATTERY_WEAK_CHARGING_V` | 13.0 | Weak charging voltage |
| `RPM_IDLE` | 800.0 | Idle speed |
| `RPM_OVERREV` | 6000.0 | Over-revving threshold |

### The helper

`in_range(metric, value)` returns whether a value is physically possible for
that metric. `models.py` uses it; so can anything else.

---

## `models.py` — the wire contract

This is the most carefully reasoned file in the repository. Every constraint
exists because of a specific failure, and the comments in the source record
them. The summary below is for humans; **read the source comments before
changing anything**, because several of these limits prevent security problems
rather than merely data-quality problems.

### `Reading`

One sampled value. Three fields, `extra="forbid"`.

| Field | Type | Validation |
|---|---|---|
| `ts` | timestamp | Must be timezone-aware; a naive value is *assumed UTC* rather than rejected, so a sloppy device still reports. Must fall within the accepted window (below). |
| `metric` | string | Must be one of the ten metrics in `obd.py` |
| `value` | float | Must be inside that metric's J1979 range |

### `TelemetryBatch`

The body of `POST /v1/telemetry`.

| Field | Type | Validation |
|---|---|---|
| `batch_id` | string | 8–64 characters, `[A-Za-z0-9_-]` only |
| `vehicle_id` | string | 1–64 characters, must start alphanumeric, then `[A-Za-z0-9_-]` |
| `readings` | list | At least one |
| `dtcs` | list of strings | Up to 64, each matching the SAE J2012 trouble-code format |

**`vehicle_id` is a claim, not an identity.** It exists so a device can state who
it believes it is. The ingest API checks it against the client certificate's
Common Name and rejects a mismatch with `403`. It is never trusted on its own.

### The constraints worth understanding

Each of these is in the source with a full explanation. They are listed here
because several are not obvious and all are load-bearing.

| Constraint | Value | Why |
|---|---|---|
| `MAX_READINGS_PER_BATCH` | 500 | **Deliberately not a model constraint.** An over-long batch must produce `413`, whereas a model failure produces `400`, so ingest checks the count *before* validating. Encoding it as a `max_length` here would return the wrong status code. |
| `MAX_DTCS_PER_BATCH` | 64 | This one *is* a model constraint, because there is no `413` row in the contract for trouble codes. Uncapped, a batch could carry ~14,000 valid codes, pass every check, and then make the processor run 14,000 serial database updates in one transaction — blowing the 30-second acknowledgement window, triggering redelivery while the first attempt still holds a connection, and multiplying load across replicas until the batch is dropped. Real OBD-II Mode 03 returns a handful of codes. |
| `TS_MAX_AGE` | 7 days | Matches the retention policy — older data is dropped on arrival anyway. More importantly, `ts` is the hypertable partition key, so a device with a wrong clock would otherwise create one chunk per distinct day it claimed. |
| `TS_MAX_SKEW` | 5 minutes | Allows for clock skew and nothing more. Far-future rows are never compressed and never dropped (both policies are age-based), fall outside the aggregate windows, and defeat the idempotency key on re-send. |
| `BATCH_ID_PATTERN` | `[A-Za-z0-9_-]+` | **A security constraint.** `batch_id` is interpolated into a NATS publish header, and the header block is a CRLF-delimited `Key: Value` list — so an unconstrained value can inject further headers, including ones that force a permanent publish rejection or purge the entire stream. |
| `VEHICLE_ID_PATTERN` | `[A-Za-z0-9][A-Za-z0-9_-]*` | **A security constraint.** `vehicle_id` goes into the NATS *subject*, and the protocol line is space-delimited: a space shifts the arguments so the message lands under another vehicle's subject. A `.` is excluded even though it is legal in a certificate name, because it is the NATS subject separator — `sim.car.0` produces a subject that does not match the stream's filter, so the publish fails, ingest answers `503`, and the device retries the same batch forever. A poison-pill livelock reached through a character that looks harmless. |

---

## `logging.py` — structured logs

```python
from fc_common.logging import setup
log = setup("ingest-api")
log.info("batch accepted", vehicle_id=vid, readings=len(batch.readings))
```

Produces one JSON object per line, with consistent field names across every
service, so logs can be aggregated and queried without per-service parsing
rules. `LOG_LEVEL` controls verbosity everywhere.

It also rehomes the web framework's own loggers onto the same JSON formatter, so
that access logs and application logs do not arrive in two different shapes.
Two behaviours are deliberate and are covered by `tests/unit/test_logging.py`:

- An access log that has been **deliberately disabled stays disabled** — calling
  `setup` does not silently re-enable it.
- Calling `setup` **twice does not kill an enabled access log**, which is easy to
  get wrong when reassigning handlers.

---

## Changing anything here

1. Read the source comments first. They record the failure each rule prevents,
   and several are security-relevant rather than cosmetic.
2. Run `python -m pytest tests/unit/test_models.py tests/unit/test_logging.py -v`.
3. Rebuild the service images — `./fc.sh up --build`.
4. If you touched the shape of a reading, check whether
   [`db/migrations/`](../../../db/migrations/README.md) needs a migration.
5. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1: leave a comment explaining
   *why*, including the failure mode, for the next agent.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| A valid-looking batch returns `400` | A reading is outside its J1979 range, or `ts` is outside the ±window | Check the error detail; it names the metric and the bound |
| `413` instead of `400` for a bad batch | Correct. The size check runs first, by design | Send fewer than 500 readings |
| `extra fields not permitted` | `extra="forbid"` on both models | Add the field to the model, or stop sending it |
| A batch with many trouble codes is rejected | `MAX_DTCS_PER_BATCH` is 64 | This cap prevents a processor livelock; do not raise it casually |
| A device with a wrong clock has all readings rejected | `ts` is outside the 7-day/5-minute window | Fix the device clock — the bound protects the partition key |

---

## Related reading

- [`libs/fc_common/README.md`](../README.md) — the package and how to install it
- [`services/ingest-api/README.md`](../../../services/ingest-api/README.md) — enforces the contract and owns the status codes
- [`services/vehicle-sim/README.md`](../../../services/vehicle-sim/README.md) — produces batches against it
- [`services/stream-processor/README.md`](../../../services/stream-processor/README.md) — consumes them
- [`db/migrations/README.md`](../../../db/migrations/README.md) — where readings land
