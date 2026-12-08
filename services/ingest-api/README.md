# `services/ingest-api/` — the only way telemetry enters

This service owns the single HTTP endpoint that accepts vehicle telemetry. It
validates every reading, decides who the sending device actually is, and places
accepted batches onto a durable message buffer. It never touches the database.

It is deliberately the narrowest surface in the system: one write endpoint, one
publish target, no reads.

Parent: [`services/README.md`](../README.md) · Source:
[`app/`](app/README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §6.1, §7.1

---

## Contents

| File | What it is |
|---|---|
| `Dockerfile` | Builds the service image. Runs as the non-root user `app`, user ID 10001. Build context is the repository root, because the image needs `libs/fc_common/`. |
| `requirements.txt` | Exact pinned dependencies: FastAPI, uvicorn, the NATS client, the Prometheus client. |
| [`app/`](app/README.md) | The Python source — three modules. |

---

## The API contract

One endpoint carries all the behaviour:

### `POST /v1/telemetry`

| Status | Meaning | When |
|---|---|---|
| `202 Accepted` | The batch was validated and published | Success |
| `400 Bad Request` | **The whole batch is rejected** | Any single reading fails validation |
| `403 Forbidden` | Identity mismatch | The `vehicle_id` in the body does not match the client certificate |
| `413 Payload Too Large` | Too big | Over 500 readings, or over the 1 MiB body cap |
| `503 Service Unavailable` | Buffer unavailable, with a `Retry-After` header | NATS is unreachable or the publish failed |

**The order of those checks is deliberate.** Size is checked *before* model
validation, so an over-long batch produces `413` and not `400`. A test asserts
this, because getting it backwards would be invisible in normal use and wrong
under load.

**`400` rejects the entire batch, not the offending reading.** Partial
acceptance would mean a device could never know what was stored, and the
`readings` table's idempotency guarantee depends on a batch being all-or-nothing.

### Supporting endpoints

| Endpoint | Purpose |
|---|---|
| `GET /healthz` | Liveness. **Never touches NATS.** |
| `GET /readyz` | Readiness. **Reports ready even while NATS is down.** |
| `GET /metrics` | Prometheus metrics |

The readiness behaviour is the counter-intuitive one and it is intentional. If
this service were marked unready when the buffer was unavailable, it would be
pulled out of the load balancer — and then it could not return the correct `503`
with `Retry-After` that tells devices to buffer and retry. Reporting ready while
degraded is what makes the outage recoverable.

---

## Identity: the single most important rule

> **The vehicle ID is whatever the *certificate* says, and never what the
> request body says.**

`app/identity.py` is the only place allowed to decide who a device is.

In production, Envoy terminates TLS, requires a client certificate signed by the
project's certificate authority, and forwards the verified subject in an
`x-forwarded-client-cert` header. This service parses the Common Name out of
that header and treats it as the authoritative vehicle ID. The `vehicle_id` in
the request body is only ever a **claim to be checked**: if it disagrees, the
request is `403`.

A device holding `sim-car-3`'s certificate therefore cannot write data as
`sim-car-7`, no matter what it puts in the body.

### The Stage 0 escape hatch

`INGEST_ALLOW_INSECURE_IDENTITY=true` makes the service fall back to trusting
the body when no certificate is present. This exists because Stage 0 has no
certificates yet, the Compose path sets it deliberately, and it disappears in
Phase 2.

**The default in code is `false`**, so an environment that forgets to mention it
fails closed. When the flag is on, the service logs a prominent warning at
startup — otherwise the insecure path would be indistinguishable from the secure
one in the logs, since every line would read `verified: true` either way.

---

## How it works

```
request
  │
  ├─ 1. Content-Length over 1 MiB?            ──> 413 (before reading the body)
  ├─ 2. body streamed, aborted if over cap    ──> 413 (mid-stream)
  ├─ 3. more than 500 readings?               ──> 413
  ├─ 4. identity from certificate header      ──> 403 on mismatch / absence
  ├─ 5. validate against fc_common model      ──> 400 on any failure
  ├─ 6. publish to NATS subject TELEMETRY.<vehicle_id>
  │        with Nats-Msg-Id: <batch_id>       ──> 503 on failure
  └─ 7. 202 Accepted
```

Points worth knowing:

- **The size check happens twice.** Once against `Content-Length`, before the
  body is read at all, and again while streaming — because a chunked request has
  no declared length and would otherwise let an unbounded body through.
- **`Nats-Msg-Id` is the deduplication key.** The buffer is configured with a
  duplicate-detection window, so the same `batch_id` published twice is stored
  once. This is what makes "duplicate batches do not double-write" true at the
  buffer rather than relying only on the database index.
- **The NATS connection is maintained in the background.** A closed connection
  is replaced by a maintainer task rather than on the request path, so a
  reconnect does not add latency to a device's POST.
- **Streams are declared at startup**, including a dead-letter queue
  (`TELEMETRY_DLQ`) that the processor uses for messages it cannot ever process.
- **Error logging is rate-limited.** A NATS outage would otherwise produce a log
  line per request; problems are counted in metrics and logged at most once per
  minute.

---

## Configuration

All variables take the `INGEST_` prefix.

| Variable | Default | What it controls |
|---|---|---|
| `INGEST_NATS_URL` | `nats://nats:4222` | Where the buffer is |
| `INGEST_STREAM_NAME` | `TELEMETRY` | Stream to publish into |
| `INGEST_SUBJECT_PREFIX` | `TELEMETRY` | Subject prefix; the vehicle ID is appended |
| `INGEST_MAX_READINGS_PER_BATCH` | `500` | Above this → `413` |
| `INGEST_MAX_BODY_BYTES` | `1048576` (1 MiB) | Above this → `413`. Matches Envoy's per-connection buffer. |
| `INGEST_ALLOW_INSECURE_IDENTITY` | `false` | Trust the body's vehicle ID when no certificate is present. **Fails closed by default.** |
| `INGEST_STREAM_MAX_AGE_SECONDS` | `86400` (24 h) | Buffer retention by age |
| `INGEST_STREAM_MAX_BYTES` | `4294967296` (4 GiB) | Buffer retention by size |
| `INGEST_STREAM_DUPLICATE_WINDOW_SECONDS` | `120` | How long `batch_id` deduplication remembers |
| `INGEST_DLQ_STREAM_NAME` | `TELEMETRY_DLQ` | Dead-letter stream name |
| `INGEST_DLQ_SUBJECT` | `TELEMETRY_DLQ` | Dead-letter subject |
| `INGEST_DLQ_MAX_AGE_SECONDS` | `604800` (7 d) | Dead-letter retention |
| `INGEST_DLQ_MAX_BYTES` | `268435456` (256 MiB) | Dead-letter size cap |
| `INGEST_RETRY_AFTER_SECONDS` | `5` | Value of the `Retry-After` header on `503` |
| `INGEST_NATS_POLL_SECONDS` | `10.0` | How often the connection maintainer checks |
| `INGEST_NATS_ERROR_LOG_SECONDS` | `60.0` | Rate limit on outage logging |
| `INGEST_HOST` | `127.0.0.1` | Listen address. **Loopback by default**, so the service is reachable only through its sidecar. |
| `INGEST_PORT` | `8080` | Listen port |

### Two defaults that are the whole security posture

- **`INGEST_HOST` defaults to `127.0.0.1`.** Envoy shares the pod's network
  namespace, so it can reach the service and nothing else in the cluster can.
  "Only reachable through Envoy" is therefore a property of the network
  namespace, not a policy someone has to maintain. The Compose path overrides
  this to `0.0.0.0` because it has no sidecar yet — and that override is exactly
  the documented Stage 0 limitation.
- **`INGEST_ALLOW_INSECURE_IDENTITY` defaults to `false`.** A manifest that
  forgets to mention it, or a new environment nobody has written yet, fails
  closed rather than open.

---

## Running it

```bash
# As part of the stack
./fc.sh up
./fc.sh logs ingest

# Directly, for debugging
python -m pip install -r requirements-dev.txt
cd services/ingest-api
INGEST_NATS_URL=nats://localhost:4222 \
INGEST_ALLOW_INSECURE_IDENTITY=true \
  python -m uvicorn app.main:app --port 8080

# Send a batch by hand
curl -sS -X POST http://localhost:8080/v1/telemetry \
  -H 'Content-Type: application/json' \
  -d '{"batch_id":"abcdef123456","vehicle_id":"sim-car-0",
       "readings":[{"ts":"2026-12-08T00:00:00Z","metric":"speed","value":50}]}'
```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `403` with a correct-looking batch | The body's `vehicle_id` does not match the certificate | Correct the body |
| `403` when you expected the body to be trusted | `INGEST_ALLOW_INSECURE_IDENTITY` is `false` — the default | Set it `true` for local use only |
| `413` on a batch that looks small | Over 500 readings, or over 1 MiB | Send smaller batches |
| `400` with no obvious bad value | One reading is outside its SAE J1979 range, or `ts` is more than 7 days old or 5 minutes in the future | The error detail names the metric and bound |
| `503` with `Retry-After` | NATS is unreachable. **Correct behaviour.** | Wait; devices buffer and backfill |
| Pod crash-loops with `Invalid value for '--port'` | Kubernetes injected `INGEST_PORT=tcp://10.96.x.x:8443` from the Service of the same name | `enableServiceLinks: false`, already set in the manifests |
| A Kubernetes HTTP health probe always fails | The service binds loopback; the probe targets the pod IP | Use an `exec` probe, as the manifests do |
| The service reports ready while NATS is down | **Intentional.** It must stay in the load balancer to return `503` | Nothing to fix |
| Devices retry one batch forever | A `vehicle_id` containing `.` produced a subject the stream filter does not match | The model forbids `.` for exactly this reason |

---

## Related reading

- [`app/README.md`](app/README.md) — module-by-module detail
- [`libs/fc_common/fc_common/README.md`](../../libs/fc_common/fc_common/README.md) — the contract this enforces
- [`deploy/envoy/README.md`](../../deploy/envoy/README.md) — the sidecar that terminates TLS and supplies identity
- [`services/stream-processor/README.md`](../stream-processor/README.md) — what drains the buffer
- [`tests/README.md`](../../tests/README.md) — `test_ingest_contract.py`, `test_identity.py`, `test_settings.py`
