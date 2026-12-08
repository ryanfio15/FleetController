# `services/ingest-api/app/` — source modules

Three modules. Between them they implement the one write endpoint in the system.

Parent: [`services/ingest-api/README.md`](../README.md)

| File | Lines | Responsibility |
|---|---|---|
| `main.py` | 584 | The application: the endpoint, the check ordering, the NATS connection lifecycle, the metrics |
| `identity.py` | 48 | Parses the verified device identity out of Envoy's header. The only place identity is decided. |
| `settings.py` | 70 | Configuration, read from `INGEST_`-prefixed environment variables |

---

## `identity.py` — small and critical

Forty-eight lines, and the whole security model of the write path rests on them.

Envoy is configured with `forward_client_cert_details`, which adds a header:

```
x-forwarded-client-cert: By=...;Hash=<sha256>;Subject="CN=sim-car-1,O=FleetController";URI=...
```

The module parses out the Common Name and the certificate fingerprint and
returns a small object with three fields:

| Field | Meaning |
|---|---|
| `vehicle_id` | The Common Name — the authoritative identity |
| `cert_fp` | The certificate's SHA-256 fingerprint, for the revocation denylist |
| `verified` | Whether a real certificate was presented |

Two parsing details matter:

- Envoy emits **one comma-separated element per certificate in the chain**, with
  the client's own certificate first. The module takes the first.
- Subject values are **quoted and may be URL-encoded**, so the value is unquoted
  before the Common Name is extracted.

An unusable or absent header yields no identity rather than a partial one.
Whether that becomes a `403` or falls back to the request body depends on
`allow_insecure_identity`, and that decision is made in `main.py`, not here.

---

## `main.py` — the application

### Request handling order

The sequence is the contract, and it is enforced in this order on purpose:

1. **`Content-Length` over the cap** → `413`, before the body is read at all.
2. **Streamed body over the cap** → `413`, aborting mid-stream. Needed because a
   chunked request declares no length.
3. **More than 500 readings** → `413`.
4. **Identity** → `403` on mismatch or absence.
5. **Model validation** → `400`, rejecting the *whole* batch.
6. **Publish to NATS** → `503` with `Retry-After` on failure.
7. **`202 Accepted`.**

Size before validation is the subtle one: reversing steps 3 and 5 would return
`400` where the contract requires `413`.

### Subject and deduplication

A batch is published to `TELEMETRY.<vehicle_id>` with the header
`Nats-Msg-Id: <batch_id>`. The stream has a duplicate-detection window, so the
same batch published twice is stored once. This is the buffer-level half of the
idempotency story; the database's unique index is the other half.

Both the subject and the header are built from validated values. The model's
character restrictions on `vehicle_id` and `batch_id` exist precisely because
these two interpolations are into a space-delimited protocol line and a
CRLF-delimited header block respectively — see
[`libs/fc_common/fc_common/README.md`](../../../libs/fc_common/fc_common/README.md).

### Connection lifecycle

- Streams, including the dead-letter stream, are declared during startup.
- A **background maintainer** replaces a closed connection, so reconnection
  never happens on a device's request path.
- Shutdown drains the connection, and tolerates a drain that raises — a
  connection that is already gone must not turn shutdown into an error.
- The application **serves before NATS is reachable.** Startup does not block on
  the buffer; a device gets a correct `503` instead of a connection refusal.

### Metrics

| Metric | Type | What it shows |
|---|---|---|
| Request counter by status | Counter | The contract in practice: how many `202`/`400`/`403`/`413`/`503` |
| Batch size | Histogram | Observed body sizes of accepted batches |
| Stream depth and bytes | Gauge | Read from NATS stream info, so buffer pressure is visible |
| NATS problem counter | Counter | Counted even when the log line is rate-limited |

### Logging

Structured JSON through `fc_common.logging`. Two deliberate behaviours:

- An accepted batch is logged with its `batch_id` and `vehicle_id`, so a device's
  complaint can be traced.
- When `allow_insecure_identity` is enabled, a **warning fires at startup**.
  Without it the insecure path would be indistinguishable from the secure one,
  because every log line reads `verified: true` either way. A matching test
  asserts the warning does *not* fire when the flag is off — a warning that
  always fires carries no information.

---

## `settings.py` — configuration

A `pydantic-settings` model with `env_prefix="INGEST_"` and `extra="ignore"`.
Every field has a default except none — all are optional here, unlike the
services that require a database connection string.

The full table of variables, defaults and meanings is in the
[service README](../README.md#configuration). Two defaults are the security
posture and are repeated here because they are easy to override by accident:

| Setting | Default | Why this default |
|---|---|---|
| `host` | `127.0.0.1` | Loopback, so only the Envoy sidecar sharing the network namespace can reach the service |
| `allow_insecure_identity` | `False` | A manifest that forgets to set it fails closed |

`extra="ignore"` matters in Kubernetes: the namespace is full of injected
variables, and the model must not reject the ones it does not recognise.

---

## Changing this service

1. Read the source comments first — the check ordering and the identity rule
   each have reasoning recorded inline.
2. Run the contract tests:
   ```bash
   python -m pytest tests/unit/test_ingest_contract.py tests/unit/test_identity.py \
                    tests/unit/test_settings.py -v
   ```
3. If you change a status code or the check order, the contract tests will fail —
   that is the point. Update the tests and the contract table in the service
   README deliberately, not incidentally.
4. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1: record *why*, including the
   failure mode you are preventing.

---

## Related reading

- [`services/ingest-api/README.md`](../README.md) — the contract, configuration and gotchas
- [`deploy/envoy/README.md`](../../../deploy/envoy/README.md) — where the identity header comes from
- [`libs/fc_common/fc_common/README.md`](../../../libs/fc_common/fc_common/README.md) — the model being validated against
