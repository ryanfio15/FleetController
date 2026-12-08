# `services/stream-processor/` — buffer to database

This service drains the message buffer into TimescaleDB. It writes readings,
records trouble codes, opens alerts that can be decided from a single sample,
and runs the SQL rollups that derive trips and sustained-condition alerts.

It is **stateless by design**, and that single decision shapes everything else
about it.

Parent: [`services/README.md`](../README.md) · Source:
[`app/`](app/README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §6.3

---

## Contents

| File | What it is |
|---|---|
| `Dockerfile` | Builds the image. Non-root user `app`, user ID 10001. Build context is the repository root. |
| `requirements.txt` | Pinned dependencies: the NATS client, `psycopg` with its connection pool, the Prometheus client. |
| [`app/`](app/README.md) | Python source — four modules. |

---

## Why stateless matters so much

KEDA (a Kubernetes autoscaler driven by queue depth) will run **up to six
replicas** of this service off one shared durable consumer. That means:

- There is **no per-vehicle ordering.** Two readings from the same car can be
  processed by different replicas, in either order.
- There is **no replica affinity.** A given car is not "owned" by a given copy.

So any in-memory window — "this car has been hot for 30 seconds" — would be
**wrong the moment it scaled past one replica**, and, crucially, would **pass
every single-replica test**. That is the trap: the bug would be invisible in
development and would appear only under the load that triggered scaling.

The answer is that anything requiring history is computed **in SQL**, on a
timer, against the database where all the data actually is. Trips and
sustained-condition alerts are therefore rollup queries, not application state.

---

## How it works

```
NATS JetStream ──pull batch of up to 100──> processor
                                               │
                                               ├─ parse against fc_common model
                                               │     malformed ──> dead-letter queue
                                               │
                                               ├─ INSERT readings  (ON CONFLICT DO NOTHING)
                                               ├─ UPSERT trouble-code episodes
                                               ├─ OPEN single-sample alerts
                                               │
                                               └─ COMMIT, then ACK
                                                     │
                                                     └─ failure ──> NAK with backoff
                                                                    or terminate to DLQ

  separately, every 60 s:  advisory lock ──> SQL rollup pass ──> trips, sustained alerts
```

### Acknowledgement discipline

**A message is acknowledged only after its rows are committed.** A crash
mid-batch means redelivery, and the unique index on `readings` absorbs the
duplicate. The result is at-least-once delivery with effectively-once storage.

### Retry versus discard — the most important logic in the service

When a database write fails, the service must decide whether the message will
ever succeed. Getting this wrong in either direction is expensive: retrying
poison forever wedges the consumer, and discarding a transient failure loses
data silently.

The decision is made on the PostgreSQL error code:

| Class | Examples | Action |
|---|---|---|
| **Infrastructure** — will likely succeed later | connection failure, pool timeout, `admin_shutdown` (the pod was drained), `too_many_connections`, `undefined_table` (the migration has not finished), `unique_violation` (a race, not a property of the payload), `serialization_failure`, a bare timeout with no error code at all | **NAK with exponential backoff.** Never discarded. |
| **Poison** — a property of the payload, will never succeed | `foreign_key_violation` (the vehicle has no row), `not_null_violation`, `check_violation`, `numeric_value_out_of_range`, `invalid_datetime_format`, `invalid_text_representation` | **Publish to the dead-letter queue, then terminate.** |
| **Unrecognised** | anything else | **Retried**, not discarded. Failing safe means keeping the data. |

Two details that are easy to get wrong and are covered by tests:

- **Poison reaches the dead-letter queue *before* the message is terminated.**
  If the dead-letter publish fails, the message stays on the stream rather than
  vanishing.
- **`undefined_table` is infrastructure, not poison.** It means the migration
  Job has not finished yet. Treating it as poison would dead-letter the entire
  first minute of a cold start.

### The SQL rollup pass

Every 60 seconds, one replica takes a PostgreSQL **advisory lock** and runs a
set of statements. The lock is transaction-scoped, so exactly one replica does
the work and a crash releases it automatically.

| Statement | What it derives |
|---|---|
| `SUSTAINED_OVERHEAT` | A coolant temperature held above the warning threshold for long enough to matter |
| `WEAK_CHARGING` | A charging voltage that stays low while the engine runs |
| `CLOSE_STALE` | Closes alerts whose condition has stopped holding |
| `CLEAR_STALE_DTC` | Closes trouble-code episodes no longer being reported |
| `TRIPS` | Gap-and-island detection: a gap of more than 180 seconds ends a trip |
| `ADVANCE_TRIPS_WATERMARK` | Moves the per-vehicle watermark forward |

Every statement is **time-bounded**. A rollup that scanned the whole hypertable
would get slower every day until it exceeded its own timeout — so each statement
is capped at a 3-hour scan window, with a 30-second statement timeout, and the
watermark in `rollup_state` records progress so work is not repeated. The
watermark only ever moves forward and is stored per vehicle, so one stalled car
cannot hold back the fleet.

A failing statement does **not** roll back the ones before it.

---

## Configuration

All variables take the `PROCESSOR_` prefix.

| Variable | Default | What it controls |
|---|---|---|
| `PROCESSOR_DB_DSN` | **required** | Database connection string. No default on purpose — a wrong default would connect somewhere unintended. |
| `PROCESSOR_NATS_URL` | `nats://nats:4222` | Where the buffer is |
| `PROCESSOR_STREAM_NAME` | `TELEMETRY` | Stream to consume |
| `PROCESSOR_SUBJECT_FILTER` | `TELEMETRY.*` | Single-token filter. A vehicle ID containing `.` would not match — which is why the model forbids it. |
| `PROCESSOR_DURABLE_NAME` | `processor` | The **shared** durable consumer name. All replicas use it; that is what makes scaling safe. |
| `PROCESSOR_DLQ_SUBJECT` | `TELEMETRY_DLQ` | Where poison goes |
| `PROCESSOR_FETCH_BATCH` | `100` | Messages pulled per fetch |
| `PROCESSOR_FETCH_TIMEOUT_SECONDS` | `1.0` | How long a fetch waits. **Raising this raises end-to-end latency.** |
| `PROCESSOR_ACK_WAIT_SECONDS` | `30` | How long the buffer waits for an acknowledgement before redelivering |
| `PROCESSOR_MAX_ACK_PENDING` | `2000` | Outstanding unacknowledged messages allowed |
| `PROCESSOR_MAX_DELIVER` | `1000` | Delivery attempts before the buffer gives up |
| `PROCESSOR_INFRA_BACKOFF_MAX_SECONDS` | `60.0` | Ceiling on the retry backoff ladder |
| `PROCESSOR_DB_POOL_MIN` | `1` | Minimum pooled connections |
| `PROCESSOR_DB_POOL_MAX` | `2` | Maximum pooled connections. Small on purpose: six replicas × a large pool would exhaust the database's connection limit. |
| `PROCESSOR_DB_CONNECT_TIMEOUT_SECONDS` | `10.0` | Connection timeout |
| `PROCESSOR_METRICS_PORT` | `9100` | Prometheus port |

> ### ⚠ `PROCESSOR_FETCH_TIMEOUT_SECONDS` is a latency floor
>
> This setting puts an independent floor under end-to-end latency, and **nothing
> reports an error** when it pushes the pipeline past the 5-second target. The
> system just gets slower and still looks healthy. The same is true of
> `SIM_BATCH_SECONDS`. If `./fc.sh verify` reports a growing `seconds_behind`,
> check both before looking anywhere else.

### Why the retry budget outlasts a pod restart

`max_deliver` is 1000, deliberately high. With a 60-second backoff ceiling, that
is a retry budget measured in hours — long enough to survive a database restart,
a node drain, or a migration that takes a while. A low value would convert a
brief outage into permanent data loss.

---

## Running it

```bash
# As part of the stack
./fc.sh up
./fc.sh logs processor

# Rehearse what KEDA will do, locally
./fc.sh scale-processor 3

# Prove no duplicates resulted
./fc.sh psql -c "SELECT count(*) - count(DISTINCT (vehicle_id, ts, metric)) AS duplicates FROM readings;"
# expected: 0
```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `seconds_behind` grows steadily | The consumer cannot keep up, or a fetch timeout was raised | Scale the processor; check the two latency floors |
| `relation "readings" does not exist` in the logs, then recovery | The migration Job has not finished. **Classified as infrastructure and retried**, by design | Nothing — it self-resolves |
| Messages accumulating in `TELEMETRY_DLQ` | Poison: usually a `foreign_key_violation` from a vehicle with no row | Keep the fleet at or below 50; see [`db/README.md`](../../db/README.md) |
| Duplicate rows in `readings` | The unique index is missing | Restore `readings_pk`; it is what makes retries safe |
| Connection exhaustion on the database | Too many replicas × too large a pool | `PROCESSOR_DB_POOL_MAX` is 2 for this reason; do not raise it casually |
| Alerts not firing for a sustained condition | The rollup pass is failing or the watermark is stuck | Check the rollup metrics and the processor logs |
| Two open alerts for one condition | The `alerts_one_open` index was altered | Restore it; escalate in place instead |
| Repeated redelivery of the same large batch | Work inside one transaction exceeded `ack_wait` | This is why trouble codes are capped at 64 per batch |

---

## Related reading

- [`app/README.md`](app/README.md) — module-by-module detail
- [`db/migrations/README.md`](../../db/migrations/README.md) — the tables, indexes and watermark this relies on
- [`services/ingest-api/README.md`](../ingest-api/README.md) — what fills the buffer
- [`deploy/k8s/base/README.md`](../../deploy/k8s/base/README.md) — the KEDA scaler
- [`tests/README.md`](../../tests/README.md) — `test_processor_ack.py`, `test_rollup_statements.py`
