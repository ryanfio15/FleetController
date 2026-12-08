# `services/vehicle-sim/` — one simulated car per process

This service stands in for an OBD-II dongle until real hardware exists. Each
process is **one vehicle**: it models a drive cycle, samples ten metrics once a
second, batches them, and sends them to the ingest API.

It does two things beyond generating plausible data, and those two things are
why it exists as a real service rather than a test script: **store-and-forward
buffering** and **correct retry semantics**.

Parent: [`services/README.md`](../README.md) · Source:
[`app/`](app/README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §G7, §6.5

---

## Contents

| File | What it is |
|---|---|
| `Dockerfile` | Builds the image. Non-root user `app`, user ID 10001. Build context is the repository root. |
| `requirements.txt` | Pinned dependencies: `httpx` for the HTTP client, the Prometheus client. |
| [`app/`](app/README.md) | Python source — four modules. |

---

## Why a simulator is worth building properly

A loop that posts random numbers would demonstrate nothing. This one exists to
make three claims *demonstrable* rather than designed:

1. **"Durable buffer; replay after failures."** Kill NATS for two minutes and
   watch the readings backfill when it returns. That only works if the client
   genuinely buffers.
2. **"Correct retry semantics."** `503`, `429` and `5xx` are retried; `400` is
   not. Retrying a malformed batch forever is a poison-pill livelock.
3. **"Physically plausible data."** Alert thresholds mean nothing against random
   values. The model produces coolant temperatures that warm up, speeds that
   accelerate and decelerate, and voltages that respond to engine state.

---

## How it works

```
  ┌──────────────────────┐          ┌────────────────────────┐
  │   sampling task      │          │   forwarding task      │
  │   every 1/sample_hz  │          │   every batch_seconds  │
  │                      │  ring    │                        │
  │  model.step()        │  buffer  │  take up to 500        │
  │  10 metrics ─────────┼─────────>┼─> POST /v1/telemetry   │
  │                      │  20,000  │     202 → drop         │
  └──────────────────────┘  max     │     400 → drop, count  │
                                    │     503/429/5xx → requeue, back off
                                    └────────────────────────┘
```

### Two tasks, not one loop — and why that is the whole point

Sampling and forwarding run as **separate asyncio tasks**. They used to share
one coroutine, and that was a real bug worth understanding:

The retry backoff ladder reaches 36 seconds per step, and the POST has its own
timeout. When both lived in one loop, a backoff **blocked sample generation**. A
60-second outage therefore spent roughly 61 seconds asleep against only about 12
seconds sampling — so **about 80% of the readings in the "gap" were never
created at all.**

A store-and-forward buffer can only backfill a timeline that was *recorded*.
Splitting the tasks is what makes the §6.5 demonstration claim literally true
rather than approximately true. A test asserts that sampling does not depend on
forwarding.

### The ring buffer

Holds up to `buffer_max_readings` (20,000), roughly 30 minutes at ten metrics
and 1 Hz. When full, the **oldest** readings are evicted and counted in a
metric, so data loss is visible rather than silent.

Ordering is preserved: batches go **oldest first**, and a requeued chunk keeps
its original position and its original `batch_id`. The `batch_id` reuse is
deliberate — it is the buffer's deduplication key, so a chunk retried after a
timeout that actually succeeded is stored once, not twice. A *new* chunk gets a
new identifier, and after a successful `202` the identifier is not reused.

### Retry behaviour

| Response | Action |
|---|---|
| `202` | Drop the chunk, reset the backoff |
| `400`, `403`, `413` | **Drop the chunk and count it.** The batch will never succeed; retrying is a livelock. |
| `429`, `500`, `502`, `503`, `504` | Requeue in original order and back off |
| Connection error / timeout | Requeue and back off |

`Retry-After` is honoured when present, and **clamped** to
`retry_max_seconds` — a server could otherwise park a device for an arbitrary
time. The header is parsed defensively: an HTTP-date form, a negative value,
`nan`, or junk all fall back to the normal ladder rather than crashing the loop.

The backoff ladder doubles, is capped, and is **jittered across the whole
ladder**, so fifty simulators recovering from one outage do not synchronise into
a thundering herd.

`max_batches_per_flush` defaults to **1**, which keeps the request rate
invariant to the backlog: a device with 30 minutes of buffered data does not
suddenly hammer ingest. The backfill is paced by the batch interval instead.

---

## Vehicle identity

Identity is the part of this service that differs most between environments.

### In Kubernetes

The simulator is a **StatefulSet** named `sim-car`, so pods are `sim-car-0`,
`sim-car-1`, and so on. Identity arrives as a plain field reference to the pod
name, and the certificate CSI driver issues each pod a certificate whose Common
Name is that same name:

```
pod name == hostname == certificate CN == vehicle_id
```

Nothing translates between the four, so nothing can disagree.

### In Docker Compose

Compose replicas have no stable ordinal, so the simulator **claims** an ordinal
from a shared volume using a lease. This emulates the StatefulSet behaviour the
cluster provides natively. The lease mechanism is more careful than it first
appears:

- A claim records its holder and a timestamp.
- A **restarted** simulator reclaims its own ordinal rather than taking a new one.
- A **killed** simulator holds its ordinal until the lease expires, so a
  restart loop does not consume the whole fleet.
- An **expired** lease is reclaimed by the next simulator to start.
- Two processes on one hostname **fail loudly** instead of silently sharing an
  identity.
- A **stolen** lease is detected rather than blindly refreshed.
- Two reapers cannot both claim the same expired lease.

The lease is refreshed **even when the car reports nothing**, so a parked
vehicle does not lose its identity.

---

## Faults you can inject

`SIM_FAULT`, or `./fc.sh fault KIND`, makes the model misbehave on purpose so
the alerting path can be demonstrated.

| Fault | What the model does | What should happen downstream |
|---|---|---|
| `none` | Healthy operation | No alerts |
| `overheat` | Coolant climbs past 110 °C and keeps going | A warning, then a critical, via the sustained-overheat rollup |
| `weak_battery` | Resting and charging voltages drop | A weak-charging alert |
| `dtc` | Reports trouble codes and lights the malfunction lamp | Trouble-code episodes recorded |
| `flatline` | Stops reporting | The vehicle goes stale in the fleet grid |

```bash
./fc.sh fault overheat
# ~2 minutes later
./fc.sh psql -c "SELECT vehicle_id, kind, severity, detail FROM alerts WHERE closed_at IS NULL;"
./fc.sh fault none
```

The two-minute delay is correct: a sustained-condition alert requires the
condition to hold, and that logic runs on a timer in SQL.

---

## Configuration

All variables take the `SIM_` prefix.

| Variable | Default | What it controls |
|---|---|---|
| `SIM_VEHICLE_ID` | `""` (derive it) | Explicit identity. When set it is passed through **untouched and not reformatted**. |
| `SIM_IDENTITY_DIR` | `/identity` | Shared volume used for ordinal claiming on the Compose path |
| `SIM_MAX_VEHICLES` | `50` | Ceiling on claimable ordinals. **Cannot raise the real cap** — that comes from the seed migration. |
| `SIM_LEASE_SECONDS` | `30.0` | Identity lease duration |
| `SIM_INGEST_URL` | `http://ingest:8080/v1/telemetry` | Where to send batches |
| `SIM_TLS_CERT` | `""` | Client certificate path. Empty means plain HTTP. |
| `SIM_TLS_KEY` | `""` | Client private key path |
| `SIM_TLS_CA` | `""` | Certificate authority to verify the server against |
| `SIM_SAMPLE_HZ` | `1.0` | Samples per second |
| `SIM_BATCH_SECONDS` | `2.0` | Send interval. **A latency floor — see the warning below.** |
| `SIM_FAULT_AFTER_SECONDS` | `60.0` | Delay before an injected fault begins |
| `SIM_BUFFER_MAX_READINGS` | `20000` | Ring buffer size, about 30 minutes |
| `SIM_MAX_READINGS_PER_BATCH` | `500` | Chunk size, matching ingest's `413` threshold |
| `SIM_RETRY_BASE_SECONDS` | `1.0` | First backoff step |
| `SIM_RETRY_MAX_SECONDS` | `30.0` | Backoff ceiling, and the clamp on `Retry-After` |
| `SIM_MAX_BATCHES_PER_FLUSH` | `1` | Keeps request rate invariant to backlog size |
| `SIM_METRICS_PORT` | `9101` | Prometheus port |

> ### ⚠ `SIM_BATCH_SECONDS` is a latency floor
>
> Raising it directly raises end-to-end latency, and **nothing reports an error**
> when it pushes the pipeline past the 5-second target. The pipeline just gets
> slower and still looks healthy. `PROCESSOR_FETCH_TIMEOUT_SECONDS` is the other
> one. If `./fc.sh verify` reports a growing `seconds_behind`, check both first.

### TLS settings fail closed

If `SIM_TLS_CA` is absent, the client does **not** fall back to the public
certificate authority bundle. A fleet device must verify against the project's
own authority or not connect at all — falling back would mean any
publicly-trusted certificate could impersonate the ingest endpoint.

The client also re-reads its certificate **in place** when the file changes, so
24-hour certificates renew without a restart. This is the opposite of Envoy's
behaviour on the server side, which reads once at startup.

---

## Running it

```bash
# As part of the stack
./fc.sh up
./fc.sh logs vehicle-sim

# Grow the fleet
./fc.sh scale 50

# Inject a fault
./fc.sh fault overheat

# A single simulator by hand
cd services/vehicle-sim
SIM_VEHICLE_ID=sim-car-0 \
SIM_INGEST_URL=http://localhost:8080/v1/telemetry \
  python -m app.main
```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `verify` says `vehicles = 2, expected 3` | A simulator crashed or could not claim an identity | `./fc.sh logs vehicle-sim` |
| Two simulators claim the same identity | Should be impossible — the lease fails loudly instead | Check for a stale `SIM_IDENTITY_DIR` volume |
| Identity lost after a restart loop | A killed simulator holds its lease until expiry, by design | Wait `SIM_LEASE_SECONDS` |
| `./fc.sh scale 55` is refused | The seed migration creates exactly 50 vehicles | See [`db/README.md`](../../db/README.md) |
| `SIM_MAX_VEHICLES=60` does not help | Deliberately cannot lift the real cap. Ingest would `202` and the processor would then silently discard on a foreign-key violation | Seed more vehicles with a migration |
| Readings missing from an outage window | Should not happen now — but did when sampling and forwarding shared a loop | Keep the two tasks separate |
| `413` responses | Chunk exceeded ingest's limits | Lower `SIM_MAX_READINGS_PER_BATCH` |
| `403` responses | The body's vehicle ID does not match the certificate | Check the identity and certificate agree |
| Fifty simulators hammering ingest after an outage | Backoff jitter and `max_batches_per_flush` prevent this | Leave both at their defaults |
| A TLS error with no obvious cause | `SIM_TLS_CA` is unset and there is no fallback, on purpose | Point it at the project authority |

---

## Related reading

- [`app/README.md`](app/README.md) — module-by-module detail, including the drive-cycle model
- [`services/ingest-api/README.md`](../ingest-api/README.md) — the contract this client speaks
- [`libs/fc_common/fc_common/README.md`](../../libs/fc_common/fc_common/README.md) — the metrics and thresholds
- [`deploy/k8s/base/README.md`](../../deploy/k8s/base/README.md) — the StatefulSet and the certificate CSI volume
- [`tests/README.md`](../../tests/README.md) — `test_sim_forwarder.py`, `test_sim_identity.py`
