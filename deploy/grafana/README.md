# `deploy/grafana/` — dashboards and data sources

Grafana's entire configuration, as files. Nothing here is clicked together in a
browser: the data sources and the dashboards are **provisioned from disk**, so
the dashboards in version control are the dashboards you see.

**There is exactly one copy.** Kubernetes generates ConfigMaps directly from
these files; Compose bind-mounts them.

Parent: [`deploy/README.md`](../README.md) · Children:
[`dashboards/`](dashboards/README.md) ·
[`provisioning/`](provisioning/README.md)

---

## Contents

| Directory | What it holds |
|---|---|
| [`dashboards/`](dashboards/README.md) | The dashboard definitions, as JSON |
| [`provisioning/`](provisioning/README.md) | How Grafana finds those dashboards, and how it connects to data |

---

## Why provision from files

Three reasons, and the third is the one that matters most:

1. **Reproducibility.** A fresh cluster comes up with the same dashboards.
2. **Review.** A dashboard change appears in a diff.
3. **The queries are security-relevant.** Grafana's database role can read
   broadly, so the restriction on what it may show is enforced in the panel SQL
   itself. If dashboards were editable in the browser, that restriction would be
   editable too.

`allowUiUpdates: false` is set for exactly that reason, and a test asserts it:
**provisioned dashboards cannot be rewritten from the browser.**

---

## The two dashboards

| Dashboard | Covers |
|---|---|
| `fleet-overview.json` | The vehicles: status, temperatures, voltages, alerts |
| `pipeline-health.json` | The machinery: ingest response codes, buffer depth, consumer lag, retry backlog |

The split is deliberate. "Is the fleet healthy" and "is the system healthy" are
different questions, and during an incident you need the second one without the
first one's noise.

Open them at:

- **<http://localhost:8088/grafana/d/fc-fleet-overview>** (Compose)
- **<http://localhost:30080/grafana/d/fc-fleet-overview>** (`kind`)

---

## The two data sources

| Data source | Type | Identifier | Connects as |
|---|---|---|---|
| TimescaleDB | PostgreSQL | `fc-timescale` | `grafana_ro` — the default data source |
| Prometheus | Prometheus | `fc-prometheus` | No credentials needed |

Full detail in
[`provisioning/datasources/README.md`](provisioning/datasources/README.md).

---

## Anonymous access, and what constrains it

Grafana runs with anonymous access **enabled**, so there is nothing to log into.
This is a documented gap, acceptable for the same reason as the read API's
header-based identity: the cluster is reachable only through an SSH bastion
tunnel.

Four things constrain it, each with a test:

| Constraint | Effect |
|---|---|
| The anonymous role is **viewer**, not admin | A visitor cannot administer Grafana |
| A viewer is not handed the panel editor by a default | The editor is off, not merely hidden |
| Grafana **refuses to be framed by another origin** | It is embedded by the web interface on the same origin only |
| Grafana makes **no outbound request** the network policy would block | No update checks, no analytics — otherwise startup would hang on a blocked call |

---

## What the panels may query — the important part

Grafana's role holds `pg_read_all_data`. That looks like a wide grant and it is;
the reason is mechanical rather than lazy. Continuous aggregates are backed by
internal materialisation hypertables, and a narrow per-table grant on the view
would miss them — so dashboards would break in a way that is genuinely hard to
diagnose.

The restriction therefore lives in the **panel SQL**, and four tests hold it in
place:

| Rule | Why |
|---|---|
| **Every raw-SQL panel carries an owner predicate** | So a dashboard cannot show one owner another owner's vehicle |
| **The vehicle picker is scoped too** | A dropdown listing every vehicle would leak the fleet even if the panels did not |
| **The scoped view fails closed and is not an injection point** | A missing variable must yield nothing, not everything |
| **No panel queries the raw `readings` hypertable** | Panels must use the continuous aggregates; querying raw data is both slow and unbounded |

Also asserted: hidden variables are declared **before** the query that uses
them, and the refresh interval is **not five seconds** — a five-second refresh
across several panels generates more database load than the entire simulated
fleet.

---

## Changing a dashboard

The honest workflow, since you cannot save from the browser:

1. Edit a panel in the Grafana UI to get the query right.
2. Use **Dashboard settings → JSON Model** to copy the JSON.
3. Paste it into the file in [`dashboards/`](dashboards/README.md).
4. Check the rules above still hold — especially the owner predicate and not
   querying raw `readings`.
5. Run the tests:
   ```bash
   python -m pytest tests/unit/test_grafana_hardening.py -v
   ```
6. Reload:
   - Compose: the provider rescans every 10 seconds, so just wait.
   - Kubernetes: `./fc.sh k8s-apply` to regenerate the ConfigMap.

---

## Configuration

The data source files use variable substitution, so no credential is committed:

| Variable | Supplied by |
|---|---|
| `FC_DB_NAME` | The environment — `.env` under Compose, the Secret in Kubernetes |
| `FC_DB_PASSWORD` | The same. The `grafana_ro` role's password. |

| Variable | Default | Effect |
|---|---|---|
| `GRAFANA_PORT` | `3000` | Host port under Compose. Configurable because 3000 is a popular port. |

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| A dashboard edit disappears on reload | `allowUiUpdates: false` — **by design** | Edit the JSON file |
| A new dashboard does not appear in the cluster | The ConfigMap was not regenerated | `./fc.sh k8s-apply` |
| A panel shows no data | The owner predicate's variable is unset, and the view fails **closed** | Check the hidden variables are declared first |
| Panels are slow and the database is loaded | A panel is querying raw `readings`, or the refresh interval was lowered | Use the aggregates; keep the interval above 5 s |
| The embedded dashboard is blank in the web interface | Grafana refuses framing from another origin | Both must be served on one origin |
| Grafana hangs at startup | It attempted an outbound call the network policy blocks | Keep update checks and analytics disabled |
| `database: ok` but panels error | The role lacks access to an aggregate's internal hypertable | This is why the grant is `pg_read_all_data` |
| A visitor can edit panels | The anonymous role is not `viewer`, or the editor default was changed | Restore both |

---

## Related reading

- [`dashboards/README.md`](dashboards/README.md) — the two dashboards in detail
- [`provisioning/README.md`](provisioning/README.md) — how provisioning works
- [`db/migrations/README.md`](../../db/migrations/README.md) — the aggregates panels query, and the `grafana_ro` role
- [`deploy/k8s/base/prometheus/README.md`](../k8s/base/prometheus/README.md) — the metrics source
- [`tests/README.md`](../../tests/README.md) — `test_grafana_hardening.py`
