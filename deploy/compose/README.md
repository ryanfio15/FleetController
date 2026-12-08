# `deploy/compose/` — the Docker Compose stack

The whole system on one machine. This is the fastest development loop and the
environment Stage 0 was demonstrated in. `./fc.sh up` starts everything here.

Parent: [`deploy/README.md`](../README.md)

---

## Contents

| File | What it is |
|---|---|
| `docker-compose.yml` | The stack: nine services and three named volumes |
| `web-ui-gateway.conf` | An nginx configuration that fronts everything on one origin. **The single place Compose and Kubernetes differ in routing.** |

---

## The services

| Service | What it is | Notes |
|---|---|---|
| `timescaledb` | The database | Holds the `timescale-data` volume |
| `migrate` | A one-shot job | Runs `db/migrate.sh` on every `up`; idempotent, so it applies nothing the second time |
| `nats` | The message buffer | JetStream enabled, holds the `nats-data` volume |
| `ingest` | The write path | Binds `0.0.0.0` here, because there is no Envoy sidecar yet |
| `processor` | Buffer → database | Scale with `./fc.sh scale-processor N` |
| `vehicle-sim` | The simulated fleet | Scale with `./fc.sh scale N`; shares the `sim-identity` volume |
| `fleet-api` | The read path | Published on `FLEET_API_PORT`, default 8081 |
| `web-ui` | The browser interface and gateway | Published on `WEB_UI_PORT`, default 8088 |
| `grafana` | Dashboards | Published on `GRAFANA_PORT`, default 3000 |

### The volumes

| Volume | Purpose | Survives `down`? |
|---|---|---|
| `timescale-data` | Database storage | Yes |
| `nats-data` | JetStream's durable buffer | Yes |
| `sim-identity` | Where simulators claim their vehicle ordinals | Yes |

`./fc.sh down` keeps all three. `./fc.sh nuke` deletes them, which is what you
want after a schema change.

---

## How this differs from the Kubernetes path

These differences are deliberate, and each is a documented Stage 0 limitation.

| | Compose | Kubernetes |
|---|---|---|
| Transport to ingest | **Plain HTTP** | Mutual TLS through Envoy |
| Ingest bind address | `0.0.0.0` — nothing fronts it | `127.0.0.1` — only the sidecar can reach it |
| Identity | `INGEST_ALLOW_INSECURE_IDENTITY=true`, claimed from a shared volume | A per-pod certificate |
| Routing | This directory's nginx gateway | An ingress controller |
| Network isolation | **None** | NetworkPolicies, default deny |
| Database credentials | Superuser | Least-privilege roles |

> **The lack of transport security here is the largest known Stage 0
> limitation.** Anything on the Docker network can forge the header that carries
> client-certificate identity. The Kubernetes path closes it.

---

## `web-ui-gateway.conf` — why it exists

In Kubernetes, an ingress controller routes `/` to the web interface, `/api` to
the read API and `/grafana` to Grafana — three backends behind one origin.

Compose has no ingress controller. Without something playing that role, the
browser would have to talk to three different ports, and then:

- the relative API path in `app.js` would break,
- Grafana could not be embedded, because it would be a different origin,
- and the content security policy would have to be loosened to permit it.

So this file bind-mounts a configuration into the `web-ui` container that
**does** proxy. The container's own `nginx.conf`
([`services/web-ui/`](../../services/web-ui/README.md)) deliberately does not.

**This is the one place the two environments differ in routing, and
`deploy/k8s/base/ingress.yaml` is the source of truth it follows.** If you add a
route to the ingress, add it here too.

A test asserts the two configurations cannot drift apart on their security
headers — both must send the same content security policy and both must refuse
to be framed by another origin.

---

## Configuration

Everything comes from `.env` in the repository root. `./fc.sh` copies
`.env.example` there on first run, and nothing needs editing to get started.

The full table is in the [repository README](../../README.md#configuration). The
ports are the settings people change most:

| Variable | Default | Why you would change it |
|---|---|---|
| `WEB_UI_PORT` | `8088` | Conflict with another service |
| `GRAFANA_PORT` | `3000` | 3000 is a popular port |
| `FLEET_API_PORT` | `8081` | Conflict |
| `SIM_COUNT` | `3` | Start with a bigger fleet |

---

## Everyday commands

```bash
./fc.sh up                      # build and start everything
./fc.sh verify                  # assert the exit criterion
./fc.sh logs                    # tail everything
./fc.sh logs ingest             # tail one service
./fc.sh scale 50                # grow the fleet
./fc.sh scale-processor 3       # rehearse what KEDA will do
./fc.sh fault overheat          # inject a fault
./fc.sh psql                    # database shell
./fc.sh down                    # stop, keep data
./fc.sh nuke                    # stop and wipe volumes
```

### Driving Compose directly

`fc.sh` is a wrapper. If you need the underlying command:

```bash
docker compose --env-file .env -f deploy/compose/docker-compose.yml ps
docker compose --env-file .env -f deploy/compose/docker-compose.yml up -d --build web-ui
docker compose --env-file .env -f deploy/compose/docker-compose.yml stop nats
```

The `--env-file` is required; without it the port and password variables are
unset.

---

## Demonstrating the durable buffer

```bash
docker compose --env-file .env -f deploy/compose/docker-compose.yml stop nats
# ingest now returns 503 with Retry-After; the simulators buffer locally
sleep 60
docker compose --env-file .env -f deploy/compose/docker-compose.yml start nats
./fc.sh verify     # the backlog drains and the lag returns to normal
```

This works because the simulator's sampling and forwarding run as separate
tasks. When they shared one loop, the retry backoff blocked sampling and roughly
80% of the readings in the gap were never recorded — so there was nothing to
backfill. See
[`services/vehicle-sim/README.md`](../../services/vehicle-sim/README.md).

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Ports already in use | Something else holds 8088, 3000 or 8081 | Change the port variables in `.env` |
| `./fc.sh verify` reports `readings_last_minute = 0` | Data is not flowing | `./fc.sh logs vehicle-sim` and `./fc.sh logs ingest` |
| `vehicles = 2, expected 3` | A simulator failed to claim an identity | `./fc.sh logs vehicle-sim`; check the `sim-identity` volume |
| Schema changes have no effect | The volume holds the old database and migrations are never re-applied | `./fc.sh nuke` then `./fc.sh up` |
| The migrate service exits immediately on a second `up` | **Correct** — it is idempotent | Nothing to fix |
| Stale web interface after an edit | The image was not rebuilt | `up -d --build web-ui` |
| `/api` returns 404 | The gateway configuration is not mounted, or a route is missing from it | Check `web-ui-gateway.conf` against `ingress.yaml` |
| Grafana embed is blank | The gateway is not fronting Grafana on the same origin | That is this file's whole job; check the mount |
| Ingest returns `503` with `Retry-After` | NATS is down. **Correct behaviour** | Start NATS; the fleet backfills |
| `./fc.sh scale 55` is refused | The seed migration creates exactly 50 vehicles | See [`db/README.md`](../../db/README.md) |
| Unset variables when running `docker compose` by hand | `--env-file .env` was omitted | Add it, or use `./fc.sh` |

---

## Related reading

- [`deploy/README.md`](../README.md) — all three environments compared
- [`deploy/k8s/base/README.md`](../k8s/base/README.md) — `ingress.yaml`, the routing source of truth
- [`services/web-ui/README.md`](../../services/web-ui/README.md) — the container's own nginx configuration
- [`db/README.md`](../../db/README.md) — the migration service
- [`deploy/grafana/README.md`](../grafana/README.md) — what Grafana is provisioned with
