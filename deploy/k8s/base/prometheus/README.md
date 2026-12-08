# `deploy/k8s/base/prometheus/` — metrics collection and alerting

Two files: what Prometheus scrapes, and what it alerts on. These are generated
into a ConfigMap by the kustomize build and mounted into the Prometheus pod
defined in `../monitoring.yaml`.

Parent: [`deploy/k8s/base/README.md`](../README.md)

---

## Contents

| File | What it is |
|---|---|
| `prometheus.yml` | Scrape configuration — five jobs, all using Kubernetes pod discovery |
| `alerts.yml` | The alert rules, grouped by subsystem |

---

## `prometheus.yml` — what gets scraped

Global `scrape_interval: 30s`. Five jobs:

| Job | Target |
|---|---|
| `prometheus` | Itself |
| `ingest` | The ingest pods' metrics port |
| `processor` | The stream-processor pods |
| `vehicle-sim` | The simulator pods |
| `timescaledb` | The Postgres exporter sidecar |

### Why `role: pod` and not `role: endpoints`

Every job uses pod discovery scoped to the `fleet` namespace, and that choice is
deliberate:

- **`role: endpoints` would need a Service per target**, and the processor has
  no Service at all — it is a consumer, nothing connects to it. Adding a Service
  purely so Prometheus could find it would be a resource that exists only to
  satisfy the monitoring system.
- **`role: pod` needs no Service, no annotation and no port rename.** It finds
  pods directly by label, which is how the workloads are already organised.

Each job yields **one target per pod**, which a test asserts — scraping a
Service would hit one arbitrary replica and silently under-report everything.

### Why this pod holds an API token

Kubernetes service discovery requires reading the pod list, so Prometheus is the
one workload in the namespace that mounts an API token. Its Role is namespaced,
covers one resource (`pods`), grants three read verbs, and is nowhere near
`secrets` — which matters, because the namespace also holds the root certificate
authority key.

A test asserts Prometheus is the **only** token-bearing pod. The moment a second
one appears, the grant stops being scoped to the workload that was reviewed for
it.

### What is deliberately not scraped

| Not scraped | Why |
|---|---|
| `fleet-api` | Its metrics share its API port, and the NetworkPolicy that allows the ingress controllers to reach that port would have to name Prometheus too. The structural fix is a separate metrics port. |
| `grafana` | Would need the policy to admit a third source on port 3000, and the `grafana_*` series are not load-bearing for any current alert |
| `cert-manager` | The certificate-expiry alert wants it, but it lives in another namespace and needs a second namespace entry plus its own Role |

These absences are recorded in the file's own comments rather than left for
someone to discover. The certificate-expiry one is the significant gap: it is the
alert that would turn the Envoy renewal cliff from a day-90 outage into a day-60
warning.

### Retention

Bounded by **both** size and time, which a test asserts. Bounding only by time
means a traffic spike fills the volume; bounding only by size means retention
silently shortens under load.

Neither the lifecycle API nor the admin API is enabled — both allow remote
deletion of time-series data.

---

## `alerts.yml` — what fires

Every rule is required to be **actionable**: a test asserts that each one names
what to do or what is broken, because an alert nobody can act on trains people
to ignore the channel.

### Collection health

| Alert | Expression | For |
|---|---|---|
| `MetricsTargetDown` | `up == 0` | 5 m |
| `IngestMetricsAbsent` | `absent(up{job="ingest"})` | 10 m |
| `PrometheusRuleEvaluationFailing` | `increase(prometheus_rule_evaluation_failures_total[15m]) > 0` | 0 m |

`IngestMetricsAbsent` covers the case `MetricsTargetDown` cannot: if discovery
stops finding the pods at all, there is no `up` series to be zero. `absent()` is
what notices that the *absence* is the fault.

`PrometheusRuleEvaluationFailing` fires immediately, because a broken rule means
every alert below it is silently not evaluating.

### Ingest and buffer

| Alert | Expression | For | Meaning |
|---|---|---|---|
| `IngestNatsDisconnected` | `min(ingest_nats_connected) == 0` | 3 m | Ingest cannot reach the buffer; it is returning `503` |
| `IngestRefusingTelemetry` | `sum(rate(ingest_requests_total{status="503"}[5m])) > 0` | 10 m | Devices are being told to retry. Correct behaviour, but not for ten minutes. |
| `JetStreamNearCapacity` | `max(jetstream_stream_bytes{stream="TELEMETRY"}) / 4294967296 > 0.8` | 15 m | The buffer is 80% full |

The capacity threshold's denominator is the **stream's configured limit** (4 GiB),
and a test asserts the two agree — a hardcoded number here would silently stop
meaning "80%" the moment the stream was resized.

### Consumer

| Alert | Expression | For | Meaning |
|---|---|---|---|
| `ProcessorConsumerLagHigh` | `max(processor_consumer_pending) > 500` | 10 m | The consumer is behind |
| `ProcessorLagSignalStale` | *(guarded expression)* | 15 m | The lag metric itself stopped updating |
| `ProcessorRetryBacklogSaturated` | `max(processor_consumer_ack_pending) > 1800` | 10 m | Approaching `max_ack_pending` (2000), beyond which the consumer wedges |
| `ProcessorDlqUnavailable` | `sum(rate(processor_dlq_total{reason="dlq_unavailable"}[10m])) > 0` | 0 m | Poison cannot be parked, so it stays on the stream |
| `ProcessorBatchesCondemned` | `sum by (reason) (rate(processor_dlq_total[10m])) > 0` | 5 m | Data is being discarded, labelled by reason |
| `ProcessorBatchesFailing` | `sum(rate(processor_batches_total{outcome="error"}[10m])) > 0` | 15 m | Writes are failing |

Three of these are more subtle than they look:

- **`ProcessorLagSignalStale` is guarded against an idle deployment.** Without
  the guard it would fire on a system with genuinely nothing to do, which is the
  fastest way to get an alert muted.
- **`ProcessorRetryBacklogSaturated` fires at 1800 against a limit of 2000** —
  deliberately *before* the consumer wedges, not when it already has.
- **`ProcessorDlqUnavailable` fires immediately**, because the dead-letter queue
  being unreachable is the condition under which poison stays on the stream and
  blocks progress.

### Rollups

| Alert | Expression | For | Meaning |
|---|---|---|---|
| `RollupPassFailing` | `sum(rate(processor_rollup_passes_total{outcome="error"}[10m])) > 0` | 0 m | The SQL pass is erroring |
| `RollupWatermarkFallingBehind` | *(watermark age)* | — | The pass is not keeping up |

**The watermark alert is the most valuable rule in the file.** A rollup that
stops produces no errors — it simply stops deriving trips and sustained-condition
alerts, which looks exactly like a quiet, healthy fleet. A test asserts the
threshold **fires before the scan window is clamped**, because once the watermark
falls outside the maximum scan horizon the rollup can never catch up on its own.

---

## Invariants the tests enforce

`tests/unit/test_monitoring.py` checks the configuration against the services
rather than against itself:

| Invariant | What it prevents |
|---|---|
| Every metric an alert names is one a service exports | A renamed metric silently never firing |
| Every metric a dashboard panel names exists too | An empty panel nobody notices |
| Every metric added by review is read by something | Metrics accumulating unused |
| No rule depends on a target that is not scraped | A rule that can never evaluate |
| The scrape jobs cover every reachable instrumented component | A component silently unmonitored |
| Each discovery job yields one target per pod | Under-reporting by scraping one replica |
| No shared-object gauge is summed | Summing a gauge that several replicas report about **one** shared object multiplies it by the replica count |
| A rule edit rolls the pod | Otherwise a rule change silently never loads |
| Thresholds match the configuration they refer to | A hardcoded number drifting from the limit it represents |

The "shared-object gauge" rule is the one most easily got wrong: buffer depth is
a property of the stream, not of the replica reporting it, so six replicas
reporting 40 pending must read as 40 and not 240.

---

## Changing these files

```bash
./fc.sh k8s-apply                               # regenerates the ConfigMap, rolls the pod
python -m pytest tests/unit/test_monitoring.py -v
```

Adding an alert:

1. Confirm the metric exists and is exported by a scraped target.
2. Make the rule **actionable** — say what is broken and what to do.
3. Choose `for:` deliberately. `0m` is for conditions where any occurrence is
   already a problem; longer windows are for conditions that are normal in
   bursts.
4. Reference a configured limit rather than a literal, so the threshold cannot
   drift from what it describes.
5. Run the tests.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| An alert never fires | The metric was renamed | The test should catch it — run the suite |
| A rule change has no effect | The pod did not roll | `./fc.sh k8s-apply` |
| Buffer depth reads six times too high | A shared-object gauge is being summed | Use `max`, not `sum` |
| Lag alerts fire on an idle system | The staleness guard was removed | Restore it |
| Prometheus is reachable from outside | It must not be published through the ingress | A test asserts this |
| The volume fills | Retention is bounded by time only | Bound by size as well |
| `fleet-api` metrics are missing | Deliberately not scraped — its metrics share its API port | Add a separate metrics port first |
| A certificate expiry surprises you at day 90 | cert-manager is not scraped | The known gap; see the file's comments |

---

## Related reading

- [`deploy/k8s/base/README.md`](../README.md) — the Prometheus Deployment, Role and RoleBinding
- [`deploy/grafana/dashboards/README.md`](../../../grafana/dashboards/README.md) — the pipeline-health dashboard built on these metrics
- [`services/README.md`](../../../../services/README.md) — which service exposes metrics where
- [`tests/README.md`](../../../../tests/README.md) — `test_monitoring.py`
