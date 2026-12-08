# `services/` — the five runnable components

This directory holds every process that actually runs in FleetController. Each
subdirectory is one service: it has its own `Dockerfile`, its own dependency
list, and its own `app/` package. Nothing here is a library — shared code lives
in [`libs/fc_common/`](../libs/fc_common/README.md).

Parent: [repository README](../README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../docs/TECHNICAL_PLAN.md)

---

## The five services

| Directory | Role | Language / framework |
|---|---|---|
| [`ingest-api/`](ingest-api/README.md) | The only way telemetry enters the system | Python, FastAPI |
| [`stream-processor/`](stream-processor/README.md) | Drains the message buffer into the database | Python, asyncio |
| [`vehicle-sim/`](vehicle-sim/README.md) | Simulates one car per process | Python, asyncio |
| [`fleet-api/`](fleet-api/README.md) | The read path that the web interface uses | Python, FastAPI |
| [`web-ui/`](web-ui/README.md) | Browser interface — three views, no build step | Static HTML/CSS/JS on nginx |

---

## How they fit together

```
vehicle-sim ──HTTP/mTLS──> ingest-api ──publish──> NATS JetStream
                                                        │
                                                        │ pull
                                                        v
                        TimescaleDB <──write── stream-processor
                             │
                             │ read-only, owner-scoped
                             v
                         fleet-api <──fetch── web-ui (browser)
```

**The write path and the read path never meet.** `ingest-api` is the sole
entrance and `fleet-api` is the sole exit. Nothing reads the database on the way
in, and nothing writes it on the way out except the single alert-acknowledgement
endpoint. This is the project's main structural decision and most of the
security model follows from it:

- `ingest-api` authenticates a **machine**, using a client certificate, and binds
  to loopback behind an Envoy sidecar that terminates TLS.
- `fleet-api` authenticates a **person**, sits behind an ingress controller, and
  binds `0.0.0.0` with ordinary HTTP health probes.

They are mirror images, and their security postures differ because their threat
models differ.

---

## Conventions every service follows

These are enforced by tests, so breaking one will fail the suite.

### 1. Configuration is environment variables under one prefix

Each service reads only variables beginning with its own prefix:

| Service | Prefix | Example |
|---|---|---|
| `ingest-api` | `INGEST_` | `INGEST_MAX_READINGS_PER_BATCH` |
| `stream-processor` | `PROCESSOR_` | `PROCESSOR_FETCH_BATCH` |
| `vehicle-sim` | `SIM_` | `SIM_SAMPLE_HZ` |
| `fleet-api` | `FLEET_` | `FLEET_ALLOW_DEV_IDENTITY` |

Settings are declared in `app/settings.py` using `pydantic-settings`, which
means a malformed value fails loudly at startup rather than producing odd
behaviour later. Every setting has a default except database connection strings,
which are deliberately required.

> **A trap this causes.** Kubernetes injects a legacy environment variable for
> every Service in the namespace, of the form `SVCNAME_PORT`. The Service in
> front of ingest is called `ingest`, so Kubernetes injects
> `INGEST_PORT=tcp://10.96.x.x:8443` — which is exactly the variable the service
> reads its listen port from. The manifests set `enableServiceLinks: false` to
> remove the whole class of conflict. See
> [`deploy/k8s/README.md`](../deploy/k8s/README.md).

### 2. Defaults fail closed

Where a setting controls security, the default is the safe value and the
*insecure* value is the one that must be stated explicitly. `allow_insecure_identity`
defaults to `False`; `host` defaults to `127.0.0.1`; `allow_dev_identity`
defaults to `False`. The Compose path overrides these deliberately, which is
why seeing them set the other way in `docker-compose.yml` is the whole
difference between environments.

### 3. Structured JSON logging

All services call `fc_common.logging.setup(name)`, which produces one JSON
object per line with consistent field names. `LOG_LEVEL` controls verbosity
everywhere.

### 4. Prometheus metrics

Each service exposes `/metrics` (the web interface does not). The ports are
fixed so that scrape configuration can be static:

| Service | Metrics port |
|---|---|
| `ingest-api` | 9100 (via Envoy) |
| `stream-processor` | 9100 |
| `vehicle-sim` | 9101 |
| `fleet-api` | shares its API port, 8081 |

### 5. Health endpoints are split

`/healthz` answers "is this process alive" and must never touch a dependency.
`/readyz` answers "can this process do useful work". The distinction matters:
`ingest-api` reports **ready even while NATS is down**, because it must still
return a correct `503` with a `Retry-After` header rather than being removed
from the load balancer.

### 6. The wire contract is shared, not duplicated

`fc_common.TelemetryBatch` is imported by the simulator, ingest and the
consumer, so a schema change cannot desynchronise producer from consumer.

---

## Building and running

### Everything at once, locally

```bash
./fc.sh up         # builds all five images and starts them
./fc.sh logs       # tail everything
./fc.sh logs ingest
```

### One service's image by hand

```bash
docker build -f services/ingest-api/Dockerfile -t fc-ingest:dev .
```

Note the build context is the **repository root**, not the service directory.
Every service image needs `libs/fc_common/`, so the `Dockerfile` paths are
written relative to the root.

### Running a service outside a container

Useful for debugging. From the repository root:

```bash
python -m pip install -r requirements-dev.txt
cd services/ingest-api
INGEST_NATS_URL=nats://localhost:4222 python -m uvicorn app.main:app --port 8080
```

---

## Dockerfile conventions

Every service image:

- Runs as a **non-root user**. The Python images use `app`, user ID 10001; the
  Kubernetes manifests assert that same ID so that it cannot drift from the
  `Dockerfile` silently.
- Pins exact dependency versions in `requirements.txt`. Those files are the
  single source of truth and are pulled into `requirements-dev.txt` by
  reference rather than copied.
- Copies `libs/fc_common/` and installs it, so the shared contract is present.

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'fc_common'` when running a service directly | The shared library is not installed into the active interpreter | `python -m pip install -r requirements-dev.txt` |
| `Invalid value for '--port'` and a crash loop in Kubernetes | Kubernetes injected `INGEST_PORT=tcp://...` | `enableServiceLinks: false` on the pod spec |
| A health probe fails every time in Kubernetes for `ingest-api` | The service binds loopback; an HTTP probe against the pod IP cannot reach it | Use an `exec` probe, as the manifests do |
| `403` from ingest with a correct-looking batch | The vehicle ID in the body does not match the certificate | Correct the body, or the certificate |
| `413` from ingest | Over 500 readings, or over 1 MiB | Send smaller batches |
| `503` from ingest with `Retry-After` | NATS is unavailable. **Correct behaviour.** | Wait; the simulator buffers and backfills |
| `401` from every `fleet-api` request | `FLEET_ALLOW_DEV_IDENTITY=false` and no real identity provider exists yet | Set it to `true` for local use |
| A `404` from `fleet-api` for a vehicle you can see in the database | Owner scoping. A 404 rather than a 403 is deliberate — a 403 would confirm the vehicle exists | Use the `admin` role |

---

## Related reading

- [`libs/fc_common/README.md`](../libs/fc_common/README.md) — the shared wire contract
- [`db/README.md`](../db/README.md) — the schema these services read and write
- [`deploy/compose/README.md`](../deploy/compose/README.md) — how they are wired locally
- [`deploy/k8s/base/README.md`](../deploy/k8s/base/README.md) — how they are wired in Kubernetes
- [`tests/README.md`](../tests/README.md) — the contract tests that hold these conventions in place
