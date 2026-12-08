# `services/vehicle-sim/app/` — source modules

Four modules: the drive-cycle model, the identity claiming logic, the
sampling/forwarding loops, and configuration.

Parent: [`services/vehicle-sim/README.md`](../README.md)

| File | Lines | Responsibility |
|---|---|---|
| `main.py` | 425 | The two asyncio tasks — sampling and forwarding — plus the ring buffer and retry ladder |
| `identity.py` | 394 | Deciding which vehicle this process is, including the Compose lease mechanism |
| `model.py` | 197 | The drive-cycle state machine that produces plausible readings |
| `settings.py` | 102 | Configuration, read from `SIM_`-prefixed environment variables |

---

## `model.py` — the car

> "A car, modelled well enough that the Grafana panels look like a car."

A random walk would satisfy the pipeline but would make every dashboard
meaningless and every alert threshold untestable. This is a small **drive-cycle
state machine** instead.

### How each value is derived

| Metric | Derivation |
|---|---|
| `speed` | From the current drive-cycle phase |
| `rpm` | From speed and a gear ratio — shift points fall out of the per-gear top speeds |
| `coolant_temp` | A first-order warming curve toward the thermostat setpoint |
| `module_voltage` | Tracks whether the alternator is turning: charging voltage when running, resting voltage when parked |
| `throttle_pos`, `engine_load` | From acceleration demand |
| `intake_temp` | Ambient, with engine-bay influence |
| `fuel_level` | Decreases with use |
| `mil_on`, `dtc_count` | Driven by injected faults |

### Constants

| Constant | Value | Meaning |
|---|---|---|
| `AMBIENT_C` | 20.0 | Ambient air temperature |
| `GEAR_TOP_KMH` | 30, 55, 85, 115, 145 | Top speed per gear. Shift points are derived from these rather than listed separately. |

Thresholds and normal envelopes come from `fc_common.obd`, so "normal coolant
temperature" has exactly one definition shared with the processor's alert rules.
If those two disagreed, an alert could fire on data the simulator considered
healthy.

### Phases

The model moves through phases — parked, idling, accelerating, cruising,
decelerating — which is what produces trip-shaped data. The trip rollup detects
journeys from gaps of more than 180 seconds, so the model has to actually stop
sometimes for trips to exist at all.

### Faults

Injectable so that each alert rule in the processor has something to fire on.
The full table is in the [service README](../README.md#faults-you-can-inject).

### Time advances by measured wall clock

The model steps forward by **measured elapsed time**, not by an assumed tick
length. Two tests cover why: the model must advance by real time, and a
**suspended process must not teleport the car** — a laptop that slept for an
hour should not produce a vehicle that travelled 100 km instantaneously.

---

## `main.py` — the two loops

### Sampling task

Every `1 / sample_hz` seconds: step the model, read ten metrics, append to the
ring buffer.

### Forwarding task

Every `batch_seconds`: take up to `max_readings_per_batch` from the **oldest**
end of the buffer, POST it, and act on the response.

**These are separate tasks on purpose.** When they shared a coroutine, the retry
backoff (up to 36 s per step) and the POST timeout blocked sample generation, so
a 60-second outage produced only about 12 seconds of readings — roughly 80% of
the gap was never recorded. A store-and-forward buffer can only backfill a
timeline that was recorded. A test asserts sampling does not depend on
forwarding.

### The ring buffer

| Property | Behaviour |
|---|---|
| Capacity | `buffer_max_readings`, default 20,000 (about 30 minutes) |
| Overflow | Evicts the **oldest** and counts the eviction in a metric, so loss is visible |
| Ordering | Oldest first; a requeued chunk keeps its original position |
| Batch identity | A requeued chunk **keeps its `batch_id`** so the buffer deduplicates it; a new chunk gets a new one; after a `202` the identifier is not reused |
| Eviction and identity | Eviction forgets the held `batch_id` |

### The retry ladder

- Doubles, capped at `retry_max_seconds`.
- **Jittered across the whole ladder**, so fifty simulators recovering from one
  outage do not synchronise into a thundering herd.
- `Retry-After` is honoured, **clamped** to `retry_max_seconds`, and parsed
  defensively: an HTTP-date, a negative number, `nan` or junk all fall back to
  the normal ladder instead of crashing the loop.
- A retryable status **stops the flush** rather than immediately trying the next
  chunk — otherwise a struggling server would be hammered.
- A rejected (`400`/`403`/`413`) batch is dropped and counted, and **does not
  stall the chunks behind it**.

### Pacing

`max_batches_per_flush` defaults to 1, which keeps the request rate invariant to
the size of the backlog. The backfill is paced by the batch interval, so
recovery is steady rather than a spike.

### The lease is refreshed even when nothing is reported

A parked or flatlined vehicle still renews its identity lease. Otherwise the
`flatline` fault would cause the vehicle to lose its identity, which is not the
failure being demonstrated.

---

## `identity.py` — which car am I?

The largest module in the service, because the Compose path has to emulate
something Kubernetes provides natively.

### Three sources, in order

1. **`SIM_VEHICLE_ID` set explicitly** — passed through untouched. Tests assert
   it is **not reformatted**: if you say `Weird_Name`, that is the identity.
2. **Kubernetes** — the pod name arrives as the hostname. `refresh_claim` is a
   no-op on this path, because the StatefulSet already guarantees uniqueness.
3. **Docker Compose** — claim an ordinal from the shared volume with a lease.

### The lease mechanism

Compose replicas have no stable ordinal, so the service claims one. The claim
records its holder and a timestamp, and the properties below are each covered by
a test because each is a way to accidentally run two cars with one identity:

| Property | Why it matters |
|---|---|
| Claims are **exclusive and ascend** | Ordinals are handed out in order, with no gaps and no collisions |
| Resolving twice in one process claims **one** ordinal | A retry during startup must not consume two identities |
| A **restarted** simulator reclaims **its own** ordinal | Otherwise a restart loop walks through the whole fleet |
| A **killed** simulator holds its ordinal until the lease expires | Prevents the same walk |
| An **expired** lease is reclaimed by the next simulator | Otherwise dead ordinals accumulate |
| A lease **one refresh overdue** is still held | Tolerates a slow tick without dropping identity |
| A **stolen** lease is **detected**, not blindly refreshed | Two processes must not both believe they hold it |
| Two processes on one hostname **fail loudly** | Silent sharing would corrupt data under one vehicle ID |
| Two reapers cannot both win the same expired claim | A race would hand one ordinal to two processes |
| An **unreadable** claim is not treated as theft | A transient read error must not trigger a takeover |
| A claim predating the holder-PID field is still reclaimable | Backward compatibility with older claim files |
| Exhausting the fleet **fails loudly** | Better than silently reusing an ordinal |

### TLS

| Behaviour | Detail |
|---|---|
| No certificate configured | Plain HTTP |
| Certificate configured | Loaded into the TLS context as a client certificate |
| **`SIM_TLS_CA` absent** | **Does not fall back to public roots.** A fleet device verifies against the project authority or does not connect. |
| Certificate renewed on disk | Detected by a change in a file stamp and **re-read in place** — no restart needed, which is what makes 24-hour certificates workable |
| Certificate missing | Reads as "no change" rather than an error |

The in-place reload is the opposite of Envoy's server-side behaviour, which
reads its certificate once at startup. That asymmetry is deliberate and is why
device certificates are short-lived while the server certificate is not.

---

## `settings.py` — configuration

`pydantic-settings` with `env_prefix="SIM_"`. Full table in the
[service README](../README.md#configuration).

Note that `max_vehicles` (50) is a **local** ceiling on claimable ordinals and
cannot raise the real cap, which comes from the seed migration. Raising it
produces vehicles that ingest accepts with `202` and the processor then discards
on a foreign-key violation — silent total data loss behind a success code. The
`fc.sh` guard refuses it for this reason.

---

## Changing this service

1. Read the inline comments. The task split and the lease properties each record
   a specific failure.
2. Run the tests:
   ```bash
   python -m pytest tests/unit/test_sim_forwarder.py tests/unit/test_sim_identity.py -v
   ```
3. **Do not merge the sampling and forwarding tasks.** That was a real bug that
   silently lost 80% of readings during an outage.
4. **Do not add a public-root TLS fallback.** Failing to connect is the correct
   outcome.
5. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1.

---

## Related reading

- [`services/vehicle-sim/README.md`](../README.md) — faults, configuration, gotchas
- [`libs/fc_common/fc_common/README.md`](../../../libs/fc_common/fc_common/README.md) — metrics, ranges and thresholds
- [`services/ingest-api/README.md`](../../ingest-api/README.md) — the contract and its status codes
- [`deploy/k8s/base/README.md`](../../../deploy/k8s/base/README.md) — the StatefulSet and per-pod certificates
