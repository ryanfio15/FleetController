# `deploy/grafana/provisioning/datasources/` — where Grafana reads data from

Two files, defining the two data sources Grafana connects to. Both are read at
container startup, with `${VARIABLE}` references substituted from the
environment so that no credential is committed.

Parent: [`deploy/grafana/provisioning/README.md`](../README.md)

---

## Contents

| File | Data source | Type |
|---|---|---|
| `timescaledb.yml` | `TimescaleDB` | PostgreSQL — the **default** |
| `prometheus.yml` | `Prometheus` | Prometheus |

---

## `timescaledb.yml` — the vehicle data

```yaml
- name: TimescaleDB
  type: postgres
  uid: fc-timescale
  url: timescaledb:5432
  user: grafana_ro
  isDefault: true
  jsonData:
    database: ${FC_DB_NAME}
    sslmode: disable
    postgresVersion: 1600
    timescaledb: true
    maxOpenConns: 4
    maxIdleConns: 2
    connMaxLifetime: 3600
  secureJsonData:
    password: ${FC_DB_PASSWORD}
```

| Setting | Value | Why |
|---|---|---|
| `uid` | `fc-timescale` | **Stable identifier.** Dashboard JSON references the data source by `uid`, so changing it silently breaks every panel. |
| `user` | `grafana_ro` | **Not the table owner.** A dedicated read role; a test asserts Grafana does not connect as the owner and does not hold the superuser password. |
| `isDefault` | `true` | A panel with no explicit data source gets this one |
| `timescaledb` | `true` | Enables Grafana's awareness of `time_bucket` and hypertables, which the panels rely on |
| `postgresVersion` | `1600` | Tells Grafana which SQL dialect features are available |
| `sslmode` | `disable` | In-cluster traffic to the database. See the note below. |
| `maxOpenConns` | `4` | **A cap that matters** — see below |
| `maxIdleConns` | `2` | Keeps a couple warm without holding the pool open |
| `connMaxLifetime` | `3600` | Recycles connections hourly |

### Why the connection pool is capped at 4

A test asserts this cap exists. The reason is that dashboards are the easiest
way to accidentally exhaust a database.

Several panels refreshing together each open a connection. With a few browser
tabs open and an uncapped pool, Grafana alone can consume every connection slot
the database has — and the first thing to fail is not Grafana but the
**stream-processor**, which can then no longer write telemetry. A dashboard
should not be able to stop ingestion.

This is the same reasoning that keeps `PROCESSOR_DB_POOL_MAX` at 2.

### Why `sslmode: disable`

The connection is in-cluster, pod to pod, and is covered by NetworkPolicy rather
than transport encryption. The project's TLS effort is spent on the device path,
which crosses an untrusted network. This is a deliberate, documented trade rather
than an oversight — mutual TLS between internal services is a service-mesh-scale
piece of work and is not in scope.

### Why the role can read broadly

`grafana_ro` holds `pg_read_all_data`. That is wider than it looks like it should
be, and the reason is mechanical: continuous aggregates are backed by internal
materialisation hypertables, and a narrow per-table grant on the view would miss
them — so dashboards would break in a way that is hard to diagnose.

The restriction is therefore enforced in the **panel SQL**: every raw-SQL panel
carries an owner predicate, the vehicle picker is scoped, and no panel may query
the raw `readings` hypertable. See
[`deploy/grafana/README.md`](../../README.md) for the full set of rules and the
tests that hold them.

---

## `prometheus.yml` — the pipeline data

```yaml
- name: Prometheus
  type: prometheus
  uid: fc-prometheus
  url: http://prometheus:9090
  isDefault: false
  jsonData:
    httpMethod: POST
    timeInterval: 30s
    incrementalQueryOverlapWindow: 10m
```

| Setting | Value | Why |
|---|---|---|
| `uid` | `fc-prometheus` | Stable identifier referenced by `pipeline-health.json` |
| `isDefault` | `false` | TimescaleDB is the default; this is opted into per panel |
| `httpMethod` | `POST` | Long queries exceed URL length limits as `GET` |
| `timeInterval` | `30s` | Matches the scrape interval, so Grafana does not request finer resolution than the data has |
| `incrementalQueryOverlapWindow` | `10m` | Re-queries a 10-minute overlap on refresh, so late-arriving samples appear rather than leaving a permanent gap at the right edge of every graph |

No credentials: Prometheus is reachable only inside the namespace, and a test
asserts it is **not published through the ingress**.

---

## Secrets

| Variable | Supplied by |
|---|---|
| `FC_DB_NAME` | `.env` under Compose; the Secret in Kubernetes |
| `FC_DB_PASSWORD` | The same — `grafana_ro`'s password, set by migration 004 |

Grafana substitutes these at startup. Tests assert the role exists, its secret
key exists, and the pod does not hold the superuser password.

---

## Changing a data source

Provisioning files are read at **startup only**:

```bash
# Compose
docker compose -f deploy/compose/docker-compose.yml restart grafana

# Kubernetes — regenerates the ConfigMap and rolls the pod
./fc.sh k8s-apply

python -m pytest tests/unit/test_grafana_hardening.py -v
```

**Do not change a `uid`.** Dashboard JSON references data sources by `uid`, so
renaming one breaks every panel that uses it, with an error that points at the
panel rather than at this file.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| Every panel errors with an unknown data source | A `uid` was changed | Restore it, or update every dashboard reference |
| A change here has no effect | Read at startup only | Restart Grafana |
| `${FC_DB_PASSWORD}` shows literally | The variable is unset in the container | Check `.env` or the Secret |
| The processor cannot get a database connection while dashboards are open | The pool cap was raised | Keep `maxOpenConns` at 4 |
| `time_bucket` is unavailable in a panel | `timescaledb: true` was removed | Restore it |
| Prometheus panels are empty | Prometheus is not running, or the service name changed | Check the workload; the URL is `http://prometheus:9090` |
| A graph always has a gap at its right edge | Late samples with no overlap window | Keep `incrementalQueryOverlapWindow` |

---

## Related reading

- [`deploy/grafana/README.md`](../../README.md) — the panel query rules and anonymous access
- [`deploy/grafana/dashboards/README.md`](../../dashboards/README.md) — what consumes these
- [`db/migrations/README.md`](../../../../db/migrations/README.md) — the `grafana_ro` role and the aggregates
- [`deploy/k8s/base/prometheus/README.md`](../../../k8s/base/prometheus/README.md) — the Prometheus deployment
