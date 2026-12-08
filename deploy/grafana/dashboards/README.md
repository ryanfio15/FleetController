# `deploy/grafana/dashboards/` — the dashboard definitions

Two JSON files. These are the dashboards: Grafana loads them from disk and will
not let the browser overwrite them.

Parent: [`deploy/grafana/README.md`](../README.md)

---

## Contents

| File | Dashboard identifier | Covers |
|---|---|---|
| `fleet-overview.json` | `fc-fleet-overview` | **The vehicles** — status, temperatures, voltages, open alerts |
| `pipeline-health.json` | — | **The machinery** — ingest response codes, buffer depth, consumer lag, retry backlog |

---

## Why two dashboards

"Is the fleet healthy?" and "is the system healthy?" are different questions
with different audiences, and during an incident you need the second one without
the first one's noise.

| | Fleet overview | Pipeline health |
|---|---|---|
| Audience | Someone operating a fleet | Someone operating the platform |
| Data source | TimescaleDB | Prometheus |
| Answers | "Which car needs attention?" | "Is data flowing, and is anything backing up?" |

A flat battery is a fleet problem. A growing consumer lag is a platform problem.
Mixing them means that during an outage every vehicle panel also looks wrong,
which tells you nothing you did not already know.

---

## `fleet-overview.json`

The vehicle-facing dashboard, embedded by the web interface's vehicle-detail
view.

Panels cover vehicle status, coolant temperature against the warning and
critical thresholds, module voltage, speed and engine speed, and currently open
alerts.

Its queries run against the **continuous aggregates** — `readings_1m` and
`readings_1h` — never the raw `readings` hypertable. A test asserts that. Raw
queries would be slow and, more importantly, unbounded: the aggregates are what
make a dashboard affordable against a table taking 43 million rows a day.

---

## `pipeline-health.json`

The platform-facing dashboard, built on Prometheus rather than the database.

It covers:

| Area | What it shows |
|---|---|
| Ingest responses | Counts by status code — the `202`/`400`/`403`/`413`/`503` contract in practice |
| Buffer depth | How many messages are waiting in JetStream |
| Consumer lag | How far behind the processor is |
| Retry backlog | Messages being retried, which is the early warning before a dead-letter |
| Rollup watermark age | How far behind the SQL rollups are |

The **watermark age** is the subtle one. A rollup pass that stops produces no
errors; it simply stops deriving trips and sustained-condition alerts, which
looks exactly like a quiet, healthy fleet. The gauge is the only thing that
distinguishes the two.

A test asserts every metric named by a Prometheus panel is one a service
actually exports — so a renamed metric breaks the build rather than silently
producing an empty panel.

---

## The rules every panel must follow

Each is enforced by `tests/unit/test_grafana_hardening.py`.

| Rule | Why it exists |
|---|---|
| **Every raw-SQL panel carries an owner predicate** | Grafana's role can read broadly, so the scope restriction lives in the panel SQL. Without it, a dashboard shows one owner another owner's vehicles. |
| **The vehicle picker is scoped** | A dropdown listing every vehicle leaks the fleet even when the panels do not |
| **The scoped view fails closed** | A missing variable must yield *nothing*, not everything. It must also not be an injection point. |
| **No panel queries raw `readings`** | Use the aggregates. Raw queries are slow and unbounded. |
| **Hidden variables are declared before the query that uses them** | Otherwise the query runs once with the variable unset, which — because the view fails closed — looks like missing data |
| **The refresh interval is not five seconds** | Several panels at 5 s generate more database load than the entire simulated fleet |

---

## Editing a dashboard

You cannot save from the browser — `allowUiUpdates: false` is set deliberately,
because the panel SQL is where the scope restriction lives.

```
1. Edit the panel in the Grafana UI until the query is right.
2. Dashboard settings -> JSON Model -> copy.
3. Paste into the file here.
4. Re-check the rules above.
5. python -m pytest tests/unit/test_grafana_hardening.py -v
6. Reload:
     Compose     - the provider rescans every 10 s; just wait
     Kubernetes  - ./fc.sh k8s-apply to regenerate the ConfigMap
```

### Adding a dashboard

1. Add the JSON file here.
2. Add it to the `grafana-dashboards` generator in
   `deploy/k8s/base/kustomization.yaml`, or it will exist locally and not in the
   cluster.
3. Update this README.
4. Run the hardening tests.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| An edit vanishes on reload | `allowUiUpdates: false`, by design | Edit the JSON |
| A new dashboard is missing in the cluster | Not added to the kustomize generator | Add it, then `./fc.sh k8s-apply` |
| A panel is empty | A scope variable is unset and the view fails closed | Declare hidden variables before the query |
| Dashboards load slowly and the database is busy | A panel queries raw `readings`, or the refresh is too frequent | Use the aggregates; keep the interval above 5 s |
| A Prometheus panel is empty after a rename | The metric no longer exists | The test should have caught it — run the suite |
| An owner sees another owner's vehicle | The owner predicate is missing from a panel | Restore it; this is the main rule |

---

## Related reading

- [`deploy/grafana/README.md`](../README.md) — provisioning, anonymous access, the query rules
- [`deploy/grafana/provisioning/datasources/README.md`](../provisioning/datasources/README.md) — the two data sources
- [`db/migrations/README.md`](../../../db/migrations/README.md) — the aggregates these query
- [`deploy/k8s/base/prometheus/README.md`](../../k8s/base/prometheus/README.md) — where the metrics come from
