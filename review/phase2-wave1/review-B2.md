# review-B2 — Phase 2 cross-review of Wave 1 (resources, throughput, queueing, scaling)

Reviewer **B2**. Phase 2 rule: Team B checks code fixes that touch resources or performance.
Scope: the six items assigned, judged against the **diffs**, not the reports. No source edited.

Read in full: `review/findings-B2.md`, `phase2-wave1/{F1,F2,F4}.md`, `findings.md` §Conflicts
resolved (1, 2, 6). Diffs read: `deploy/envoy/envoy.yaml`, `services/ingest-api/Dockerfile`,
`services/stream-processor/app/{main,rollup,settings}.py`,
`services/vehicle-sim/app/{main,settings,model}.py`, `services/fleet-api/app/queries.py`,
`db/migrations/004_retention_rollup_state_and_roles.sql`, `tests/unit/test_envoy_config.py`.
Unchanged files re-read for the arithmetic: `deploy/k8s/base/{ingest,processor,vehicle-sim}.yaml`,
`deploy/grafana/dashboards/fleet-overview.json`, `fc.sh` (KEDA pin), `services/fleet-api/app/settings.py`.

Guardrails observed: no FABRIC/fablib/`.venv-fabric`, no cluster writes, `KUBECONFIG` never set,
`make-ca.sh` not run, Docker state untouched, read-only git, nothing installed, no secrets opened.

## Verdict table

| # | Item | Verdict |
|---|---|---|
| 1 | B-110 `circuit_breakers` 32/64/64 on `ingest_api` | **CHANGES REQUESTED** |
| 2 | A-011 `local_ratelimit` not implemented → REPORT.md §6 | **APPROVE** (one required correction to the §6 text) |
| 3 | `max_deliver` 5 → 1000 + exponential backoff | **CHANGES REQUESTED** (direction approved) |
| 4 | `--limit-concurrency 32` vs the liveness probe | **CHANGES REQUESTED** — same single edit as item 1 |
| 5 | `max_batches_per_flush: 4` | **APPROVE** (two recommendations) |
| 6 | `MAX_SCAN_HOURS: 12` + `rollup_state` watermark | **CHANGES REQUESTED** (mechanism confirmed correct) |

---

## 1. B-110 — `circuit_breakers` on the `ingest_api` cluster → CHANGES REQUESTED

The block landed exactly as I specified it (`envoy.yaml:233-255`), `retry_policy` is absent, and
`test_envoy_config.py:212-238` pins both the thresholds and the absence of the retry policy. The
*shape* is right. The **numbers are now wrong**, because they were written in Phase 1 against a path
that had no second bound, and A-003 has since put a tighter bound one hop downstream.

### The topology of the two bounds

`ingest_api` has no `http2_protocol_options` / `typed_extension_protocol_options`, so the upstream is
HTTP/1.1 and Envoy's pool uses **one connection per in-flight request**. Therefore:

* `max_connections: 64` is the real admitted-concurrency cap (and `max_requests: 64` binds at the
  same number — it is the h2 knob, here redundant-but-harmless);
* `max_pending_requests: 32` is the queue in front of it.

So Envoy admits **64 concurrent** and queues **32** — it sheds (503, `response_flags: UO`) only at
**96 offered**. One hop later, `--limit-concurrency 32` makes uvicorn answer 503 above **32**
in-flight.

**The ordering is inverted. The app's bound is 2× tighter than the proxy's, so the proxy never sheds
first.** Consequences:

1. **The proxy-side 503 the comment advertises and the test asserts is unreachable below 96 offered
   requests per pod.** Everything between 33 and 95 is refused by uvicorn, not by Envoy, with no `UO`
   flag — i.e. the new access-log field (A-012) that exists to diagnose breaker trips stays empty
   through the entire range where shedding actually happens.
2. **At the documented load the breaker is dead, not merely loose.** Each sim holds at most **one**
   in-flight POST (`flush()` awaits each `client.post` serially), so fleet-wide concurrency is
   bounded by the vehicle count: 50. With `replicas: 2` that is ~25/pod — and because `httpx.AsyncClient`
   holds a persistent connection, kube-proxy pins each sim to one pod for the life of that connection,
   so the split is binomial, not even: sd = √(50·0.25) = 3.5, so ~32–35 on one pod at 2σ. **64 is
   above every value reachable at 50 vehicles.** The breaker starts doing work at ~130 vehicles on two
   pods, or against a non-sim client that opens many concurrent streams — which is A-011's threat
   model, not this fleet's.
3. **32 at the app is marginal against the fleet's own ceiling, and breached outright in the
   single-pod case.** `PodDisruptionBudget: minAvailable: 1` plus a rollout or a node drain can take
   ingest to one pod. All 50 sims then land on it. During a NATS stall each request occupies its slot
   for the full `publish(..., timeout=5)`, so offered concurrency is 50 against a 32-slot app bound —
   **guaranteed breach** — while Envoy (64) forwards all 50 without complaint. See item 4 for what that
   does to the probe.

### Required change

Make the proxy shed before the app's budget is exhausted, and reserve headroom for the two traffic
sources that **do not pass through the breaker-protected route** — the `exec` probes (which call
`127.0.0.1:8080` inside the container) and nothing else — plus the `/metrics` scrape, which *does*
route to the same `ingest_api` cluster from the observability listener and therefore shares both budgets.

> **Required:** set `max_connections: 24` and `max_requests: 24` on the `DEFAULT` threshold (any value
> ≤ 24 works; 24 leaves ≥ 8 of uvicorn's 32 slots permanently free for the liveness probe, the
> readiness probe and the scrape). Keep `max_pending_requests: 32`. Update
> `test_envoy_config.py:212-238` to the new numbers. **Do not** fix this by raising
> `INGEST_LIMIT_CONCURRENCY` instead: at 64 the worst-case body residency becomes ~64 MiB of bodies
> (~192 MiB with Starlette's chunk list and the parsed document) against a 256Mi limit, which is the
> OOM A-003 exists to prevent.

With Envoy at 24, uvicorn's 32 stops being the first valve in Kubernetes and remains the only valve
under Compose, where there is no Envoy — which is the right division of labour and is what F1's own
Dockerfile comment claims ("a cap that exists in only one of the two environments is not a cap").

### Recommendation, not required

`max_pending_requests: 32` was sized against Envoy's 1024 default, not against this service. With
24 admitted and a 5 s worst-case service time, a full queue adds 32/24 × 5 ≈ **6.7 s** of latency
against a p99 < 100 ms SLO — survivable (the device's own timeout is 10 s and the route timeout 30 s)
but it means the queue, again, sets latency in the bad case. Since every device holds only one request
in flight, a deep queue buys no throughput. **8** holds queue delay under ~2 s. Worth doing when §9's
SLO is next defended.

---

## 2. A-011's `local_ratelimit` — APPROVE the omission; one required correction to the §6 text

### The arithmetic, verified independently of F1

From the repo, not from the report:

* `services/vehicle-sim/app/settings.py:38,45` — `sample_hz: 1.0`, `batch_seconds: 2.0`.
* `deploy/k8s/base/vehicle-sim.yaml` — `SIM_SAMPLE_HZ: "1"`, `SIM_BATCH_SECONDS: "2"`. The k8s
  override agrees with the default; F4's Compose change is `${SIM_BATCH_SECONDS:-2}`, also 2.
* ⇒ **1 POST / 2 s / vehicle = 0.5 req/s**; `max_vehicles: 50` ⇒ **25 req/s fleet-wide**;
  `ingest.yaml` `replicas: 2`, HPA 2→4 ⇒ **12.5 req/s per pod** at the floor.

A listener-wide 2 req/s bucket against 12.5 req/s per pod is **6.25× below demand** and would reject
**84%** of legitimate telemetry (1 − 2/12.5). F1's figures are correct. Two points that make the case
*stronger* than F1 put it:

* The per-pod rate is not uniformly 12.5. Persistent connections pin each sim to one pod, so at 2σ one
  pod carries ~32 of 50 vehicles ⇒ ~**16 req/s**, i.e. 8× below the bucket. And on a single surviving
  pod it is 25 req/s ⇒ 12.5× below.
* A per-listener bucket is a **fixed** rate against a fleet-proportional demand, so it does not scale
  with the HPA or with the fleet. The bucket is the wrong *shape* for the control objective, not just
  the wrong size — which is the real reason this does not belong in the config.

Per-connection: 2 req/s against 0.5 req/s per vehicle is **4× headroom**, confirmed, and
per-connection ≠ per-device (one device can open many connections; one connection can be reused by a
proxy). Envoy v1.32's local rate limit takes descriptors from statically enumerated
header/metadata values — there is no "one bucket per distinct client certificate" form — so F1's
conclusion that the per-device bucket is unbuildable here is correct.

**Verdict: agree. It goes to REPORT.md §6 as a recommendation and is not implemented.** F1's
observation that A-011's burst figure of 30 is stale is also right, and for a second reason F1 did not
give: with `max_batches_per_flush: 4` *and* the pacing sleep in `forward_loop`, the per-device burst
is 4 POSTs then ≥1 s, so no device can present a 30-request burst at all.

### Required correction to F1's coverage claim

F1 writes that B-110's circuit breaker "bounds the per-pod queue, covering part of what the rate
limiter was for", and that with `DiscardPolicy.NEW` "the residual is a 503 rate rather than data loss".
The first half is true and the framing of the second half is not. **The §6 write-up must not say the
rate limiter is mostly covered.**

* A circuit breaker bounds **concurrency**, not **rate**. A device issuing 1,000 small, fast-succeeding
  POSTs/s never raises concurrency above ~2 (each completes in ~2–3 ms) so it never trips a
  concurrency breaker, while consuming 40× the entire fleet's publish budget and filling JetStream 40×
  faster. **The abuse case A-011 names is exactly the case B-110 cannot see.**
* `DiscardPolicy.NEW` does not contain that abuse, it *redistributes* it. Once one device fills the
  stream, the publish is rejected for **every** device, ingest returns 503 fleet-wide, and all 50
  vehicles back off. Per B-103's steady state (3.4 GiB of 4 GiB at 50 cars with zero backlog), the
  headroom one abuser has to chew through is ~0.6 GiB ≈ 370k messages. So the residual is **not** "a
  503 rate"; it is **one device's ability to cause a fleet-wide ingestion outage**, converted from
  silent loss into loud unavailability. That is a better failure, and it is still a single-device
  fleet-wide failure.
* The cheap remedy belongs in the app, not in Envoy: ingest already has the **verified** `vehicle_id`
  from the XFCC header, so a per-`vehicle_id` token bucket (say 2 req/s steady, burst 8 — 4× the
  honest rate, per-device, and it scales with nothing) is ~20 lines in `main.py` and is the only form
  that bounds the actual threat. **§6 should recommend that instead of `local_ratelimit`.**

---

## 3. `max_deliver` 5 → 1000 with exponential backoff → CHANGES REQUESTED (direction approved)

### What the diff does, queueing-wise

`settings.py:40,43` (`max_deliver: 1000`, `infra_backoff_max_seconds: 60.0`) + `main.py:245`
(`_infra_backoff` = `min(60, 2**(attempt-1))`) + `main.py:273-298` (`_reject`). Backoff ladder is
1, 2, 4, 8, 16, 32, 60, 60, … so 1000 deliveries ≈ 993·60 + 63 ≈ **59,643 s ≈ 16.6 h**. F2's "~16 h"
checks out as an upper bound.

**Correction to the budget figure.** The handler is serial and `pool.connection()` carries psycopg's
default 30 s wait, so during a DB outage a fetch of up to `fetch_batch: 100` messages takes up to
100 × 30 s to work through. `ack_wait: 30s` expires on every message still queued behind the handler,
and an ack_wait expiry is a redelivery that increments `num_delivered` **independently of the backoff
ladder**. So the real redelivery interval for the bulk of an in-flight batch is `ack_wait` (30 s), not
60 s, and the realised budget is **~8 h, not 16 h**. Immaterial to the verdict; the comment at
`settings.py:36-39` states a precision it does not have.

**The binding limit is not `max_age`.** F2 justifies 1000 as "comfortably past the stream's 24 h
`max_age`, which is the real limit". It is not. Per B-103, at 50 cars the stream sits at **3.4 GiB of
4 GiB with zero backlog** because `max_age` retains everything, so the headroom available to a backlog
is ~0.6 GiB ≈ 370k messages ≈ **4.1 h at 25 msg/s** — and above ~58 vehicles `max_bytes` binds
sooner still. The retry budget is therefore bounded by the stream's **byte** capacity, ~4 h, not by
24 h. 16 h of budget past a 4 h stream is harmless over-provisioning (the DLQ keeps the slots empty),
but the stated rationale is wrong and the number that would actually be coherent is ~300.

### The KEDA interaction — this is the important part, and the change is a net *fix* to P-2

`_publish_lag()` (`main.py:349-355`) exports `PENDING` from `info.num_pending` only. `num_pending` is
the count of stream messages **not yet delivered** to the consumer; the retry backlog lives in
`num_ack_pending`. So:

* **Before (max_deliver 5):** a DB outage condemned each message after ~25 s. Terminated messages left
  the ack-pending set, the consumer kept fetching, and `num_pending` **stayed near zero while 100% of
  telemetry was being destroyed.** KEDA's `lagThreshold: 500` saw no lag and held at
  `minReplicaCount: 1`. **That is P-2's camouflage, on the consumer side, and `max_deliver: 5` was
  half of its mechanism.**
* **After (max_deliver 1000):** nothing is terminated. `num_ack_pending` fills to
  `max_ack_pending: 2000` (~80 s of a 50-car fleet), JetStream stops delivering, and `num_pending`
  then grows at the true arrival rate — 25 msg/s = 1,500/min. **The signal becomes honest.**

**So F2's change removes the camouflage rather than recreating it, and it is the consumer-side half of
P-2's fix (A-006's `DiscardPolicy.NEW` is the publisher-side half). On the question asked, the answer
is: the retry backlog does not inflate KEDA's metric, because `num_pending` excludes it.** I checked
the direction both ways and it holds either way: KEDA 2.16.1 is pinned at `fc.sh:48`, and whether that
version's `nats-jetstream` scaler reads `num_pending` alone or `num_pending + num_ack_pending`, the
metric now **rises** during loss instead of falling. The former understates the backlog by up to 2000;
the latter adds a bounded constant. Neither inverts. *(Which of the two it is, is a KEDA-internal I
cannot verify offline — like B-106's reachability, treat it as needing one live check before it is
written up as fact. It does not change the verdict.)*

**What it unmasks, and why that is now load-bearing.** With an honest signal, `ceil(lag/500)` reaches
6 replicas about **two minutes** into any DB outage — where before it stayed at 1. Three
consequences, all mine:

1. `db_pool_max: 4` is unchanged (`settings.py:47`), so 6 replicas = **24 connections** against B-005's
   measured `max_connections = 50`. `findings.md` §Conflicts item 1 resolved this as
   `PROCESSOR_DB_POOL_MAX=2`; **it has not landed** — `deploy/k8s/base/processor.yaml` is untouched in
   this wave.
2. `main()` does `await pool.open(wait=True, timeout=60)` (`main.py:371`), so **a replica started while
   the database is down cannot start** — it raises and the container exits. KEDA scaling to 6 during a
   DB outage therefore produces up to 5 CrashLoopBackOff pods. Previously unreachable, because the
   camouflage kept the replica count at 1.
3. Scaling up is the *wrong* control action when the constraint is the single writer (B-109). The lag
   signal cannot distinguish "consumer-bound" from "DB-bound", which is exactly why B-109 asks for the
   second, drain-rate trigger.

Net: **strictly better than before** — data survives, failure is visible, loss is no longer silent —
but the wave converts a silent-data-loss failure into a visible crash-loop-plus-connection-storm
failure, and the Stage 3 "kill the database" drill will now show it.

### Required changes

> **Required 3a (3 lines, same function, no extra round-trip):** export the retry backlog. Add a
> second gauge beside `PENDING` and set it from `info.num_ack_pending` in `_publish_lag()`. The wave
> introduces a 2000-slot, multi-hour-deep retry queue and **exports no metric for its depth**: the only
> observable today is `BATCHES{outcome="error"}` incrementing, which cannot distinguish 5 messages
> retrying from 2000 messages wedged — and 2000 wedged messages is a fully stalled consumer. This is
> the single cheapest item in my re-review and the one without which none of the rest is diagnosable.
>
> **Required 3b (sequencing):** land `PROCESSOR_DB_POOL_MAX=2` (`findings.md` §Conflicts item 1,
> already adjudicated) **in the same wave as this change, not after it.** The honest lag signal makes
> the 6-replica scale-up reachable on the first DB restart; at `db_pool_max: 4` that is 24 of 50
> connections opened against a database that is still recovering. Item 6's note on fleet-api's pool
> (4 → 10 in this same wave) makes the total budget tighter again: 24 + 10 + backup 1 + migrate 1 =
> **36 of 50 before Grafana opens one connection**, against B-114's uncapped Grafana datasource.
>
> **Required 3c (one comment):** correct `settings.py:36-39` — the budget is ~8 h under `ack_wait`
> expiry, and it is bounded in practice by the stream's **byte** capacity (~4 h at 50 cars per B-103),
> not by the 24 h `max_age`.

### Residual risk I am accepting, recorded

The `dlq_unavailable` path (`main.py:291-296`) naks instead of terminating — correct, and I agree with
F1 and F2 that terminating a batch you failed to record anywhere is the silent loss A-101 is about.
But it means a **systematic** poison class plus an unreachable DLQ fills all 2000 ack-pending slots
with messages that can never leave, wedging the consumer for hours. The realistic trigger is a rolling
upgrade in which the processor carries a newer `fc_common` than ingest (A-002's `vehicle_id` charset
and A-014's 64-DTC cap are both model tightenings landed this wave), so the processor condemns batches
that ingest accepted. Required 3a makes this visible in one glance; given that, I do not ask for a
config change. **An alert on `processor_dlq_total{reason="dlq_unavailable"} > 0` belongs in the B-207
observability batch.**

---

## 4. `--limit-concurrency 32` and the liveness probe → CHANGES REQUESTED (same edit as item 1)

F1's residual-risk note is correct, and the mechanism is worse than "a sustained flood could restart
the pod", because **the probes do not pass through Envoy at all**:

```
livenessProbe:  exec: python -c import urllib.request;urllib.request.urlopen('http://127.0.0.1:8080/healthz')
readinessProbe: exec: python -c ... ('http://127.0.0.1:8080/readyz')
```
(`deploy/k8s/base/ingest.yaml`, ingest-api container — `exec` precisely because the app binds
127.0.0.1 and kubelet probes the pod IP.)

So both probes are ordinary in-flight requests counted against uvicorn's 32. `urlopen` raises
`HTTPError` on 503, the `python -c` exits non-zero, the probe fails. `periodSeconds: 10` with the
default `failureThreshold: 3` ⇒ **~30 s of sustained >32 in-flight restarts the pod.**

Is it reachable at the documented load? Yes, in one specific and entirely ordinary case.

* Normal: Little's law gives concurrency = 12.5 req/s × ~3 ms ≈ **0.04**. 32 is ~800× steady state.
  F1's "~1" is right and 32 is not the wrong number for the steady state.
* Two pods, NATS stalling (publish awaits its full 5 s): offered concurrency per pod is capped by the
  **vehicle count**, not by arrival rate × latency, because each sim holds one request in flight. ~25
  per pod average, ~32–35 at 2σ with connection pinning. **Marginal — breaches occasionally.**
* **One pod (PDB `minAvailable: 1` during a drain, or a rollout, or a restart) with NATS stalling: all
  50 sims on one pod, every slot held for 5 s ⇒ 50 in-flight against 32. The breach is certain, the
  probe is refused, and the pod restarts — taking ingestion to zero.** Envoy at 64 forwards all 50
  without shedding, so the proxy contributes nothing in exactly the scenario that matters.

There is a second-order irony worth recording: A-008 decoupled `/healthz` and `/readyz` from NATS so a
NATS outage could not CrashLoopBackOff ingest. A-003's concurrency limit re-creates that failure by a
different route — the probe never reaches the handler that would have returned 200.

### Ruling

**32 is the right number and needs no change; the probe needs no separate path** (uvicorn's
`--limit-concurrency` has no per-path exemption, so a separate path would not help anyway, and adding
a second uvicorn/port for probes is disproportionate). **The fix is item 1's edit and nothing else:**
with Envoy admitting ≤ 24, uvicorn in Kubernetes never sees more than ~24 proxied requests + 2 probes
+ a 15 s scrape ≈ 27 of 32, so **≥ 5 slots are permanently available to the probe** and the
single-surviving-pod case sheds its excess 26 requests at the proxy as retryable `UO` 503s, which the
sim already handles. Under Compose there is no Envoy and no kubelet, so 32 is the only bound and the
stakes are a healthcheck, not a restart.

> **Required:** nothing additional. Item 1's `max_connections`/`max_requests` → 24 discharges this
> item. If the lead decides *not* to take item 1's edit, then this becomes a separate
> CHANGES REQUESTED and the alternative is `failureThreshold: 6` on the liveness probe plus an
> accepted-risk note — strictly worse, because it trades a restart for a 60 s blind spot.

---

## 5. `max_batches_per_flush: 4` → APPROVE

Checked against B-103's L10 (unthrottled recovery re-triggers L0) and §8.2/§15's backfill demo
("`kill nats` — sim buffers, backfills"; Stage 1 exit "30 min at 50 cars, lag drains, no loss").

### Arithmetic

Per sim: `max_readings_per_batch: 500`, `buffer_max_readings: 20_000` ⇒ 40 chunks to drain a full
buffer. `flush()` returns after 4 POSTs (`main.py:139-141`); `forward_loop` then sleeps
`1.0 / sample_hz` = **1.0 s** before the next flush (`main.py:333-338`).

* Drain rate: 4 × 500 = **2,000 readings/s per sim**, plus POST latency (~4 × 10 ms).
* Generation rate: 10 metrics × 1 Hz = **10 readings/s per sim**.
* **Margin = 200×.** The throttle cannot make the backfill slower than the sim generates, and the
  buffer always empties — by a factor of 200, not a factor of 1.2. The question's failure mode is
  comfortably avoided.
* A 30-minute outage buffers 18,000 readings (under the 20,000 cap, so no `buffer_full` drop) and
  drains in **~9–10 s per sim**. §6.5's "cap ~30 min" and §15's "backfills on return" both hold with
  room to spare. B-103's replay-window analysis is unaffected: the sim-side buffer is 30 min and the
  JetStream window is the separate, longer constraint.

### Why this fix was necessary rather than merely nice

A-305 (same file, same wave) split sampling from forwarding, so **for the first time the 20,000-reading
buffer actually fills.** Before the split, my L8 link measured ~80% of an outage's readings as never
generated, so a 5-minute outage queued ~200 readings where a real device queues 3,000 — the stampede
A-311 prevents was not reachable. **A-305 made the stampede real and A-311 bounds it; shipping A-305
without A-311 would have created a new failure mode.** The pairing in one wave is correct.

### Residual, recorded not required

Fleet-wide the throttle still permits **50 sims × 4 POSTs/s = 200 POSTs/s** against a steady state of
25 — an 8× request burst and a **200× row burst** (100,000 readings/s vs 500) sustained for ~10 s.
Where it lands is the right place: ingest absorbs it (concurrency stays ≤ 1 per sim, ~25/pod, under
both item 1 bounds), JetStream takes ~7 MB/s for 10 s = ~70 MB which fits the ~0.6 GiB headroom, and
the queue then drains at the processor's rate — bounded, durable and metered, which is exactly where
backpressure should accumulate. So the burst is acceptable. Two notes for whoever tunes it next:

* **The pacing constant is the sampling frequency.** `await _sleep(1.0 / settings.sample_hz)` makes
  the backfill rate a function of `sample_hz`, so raising sampling fidelity to 10 Hz — a data decision
  — silently makes the backfill 10× more aggressive. This is the same category error B-113 flagged
  about `SIM_BATCH_SECONDS` being a capacity parameter dressed as a latency one. A separate
  `backfill_pause_seconds` is one line and makes the knob say what it does.
* **4 is calibrated against nothing.** The honest way to express the intent is a target drain multiple
  over steady state; 4 batches/s is 200×. If the lead wants the demo to show *paced* recovery rather
  than *instant* recovery, 1 batch per 10 s is 5× steady state and drains a 30-minute outage in ~6
  minutes.

---

## 6. `MAX_SCAN_HOURS: 12` + the `rollup_state` watermark → CHANGES REQUESTED, and the revised wall

This is the fix for B-104. The mechanism is right and one constant is wrong in a way that costs most
of the benefit in a documented demo path.

### The watermark does remove the fixed-interval O(N) rescan — conditionally

`rollup.py:171` (`bookmark` CTE), `:244` (`ADVANCE_TRIPS_WATERMARK`), `004:37-50` (`rollup_state` +
seed), `004:62` (`readings_metric_ts`), `004:124` (2 h chunks). Three things had to be true and are:

1. `bookmark` drives TRIPS' lower bound from `max(watermark) - 10 minutes`, so the window is
   data-derived, not clock-derived. The fixed `now() - INTERVAL '6 hours'` is gone.
2. The `is_start` test is now a correlated `NOT EXISTS` against `readings` **itself**, not against the
   scanned window, so narrowing the window can no longer manufacture a session start. That is what
   makes narrowing *safe*; without it, a narrow window would be a phantom-trip generator. Correct, and
   the right order of operations.
3. `readings_metric_ts (metric, ts DESC) INCLUDE (vehicle_id, value)` finally supports the
   metric-leading predicate, and 2 h chunks make chunk exclusion do real work. Together these turn a
   43–86 M **heap**-row pass into an index-only candidate scan.

**But the watermark is fleet-wide and pinned by the single longest in-progress trip.** And
`model.py:98-100` reads:

```python
parks = self.rng.random() < 0.3 and not (self.fault_active and self.fault == "overheat")
```

**An overheating car never parks, by deliberate design.** Its rpm series never gaps for 180 s, its
trip row's `ended_at` keeps advancing, it stays "in progress" forever, and
`min(started_at) WHERE ended_at > now() - 180s` is pinned at its start. The watermark stops advancing;
`greatest(watermark - 10 min, now() - 12 h)` then resolves to the clamp, and the steady-state scan
window becomes **a rolling 12 hours — 2× wider than the 6-hour window P-5/A-105/B-104 was filed
against.** `./fc.sh fault overheat` is a documented demo path (§6.5, §8.2), so this is not a corner
case; it is the headline demo. A real fleet reaches the same state with any vehicle driven >12 h
(a delivery van, a generator, a fleet in another timezone).

The same clamp also governs the "watermark stops advancing for any other reason" case the migration
comment names — and a backstop set *above* the defect it backstops is not a backstop.

#### Scan cost, both branches, at 50 vehicles

Candidate rows are `metric='rpm' AND value>400`, i.e. ~65% duty cycle on the drive-cycle state
machine (PARKED is 200–400 s against 180 s of gap threshold, entered with p=0.3 after each
decel-to-stop ⇒ ~10 min of driving per ~5 min parked):

| | window | candidates / pass | + correlated probes | per second |
|---|---|---|---|---|
| **pre-wave** | 6 h fixed | 43–86 M **heap rows** | — | 720k–1.4 M rows/s |
| **post-wave, healthy** | ~30–55 min | ~78–88 k index-only | ~88 k | **~3,000/s** |
| **post-wave, clamped** | 12 h | ~1.4 M index-only | ~1.4 M | **~47,000/s** |

Healthy is a **~250–450×** reduction. Clamped is **~15–30×** — real, but it throws away an order of
magnitude, and the probe count is now the dominant term in a pass that has a 30 s `statement_timeout`
(A-105) above it.

Translating to where the *rollup* stops completing in its 60 s period, at ~1 M warm index
tuple+probe pairs/s against a 30 s budget:

* healthy (≈2,700 s window): N ≈ 30 M / (2,700 × 0.65 × 2) ≈ **~8,500 vehicles**;
* clamped (43,200 s window): N ≈ **~535 vehicles**.

**`MAX_SCAN_HOURS: 12` puts the rollup wall back within 7% of where B-104 measured it.** With
`MAX_SCAN_HOURS: 2` (one chunk) the clamped branch is ~3,200.

### Required changes

> **Required 6a:** either make the watermark per-vehicle (a `rollup_state` row per `vehicle_id`, or a
> per-vehicle floor derived from `trips`) so one long drive cannot pin the fleet — the correct fix —
> **or**, as the one-constant version, set `MAX_SCAN_HOURS` to **2** (one chunk) and at most **6**.
> Six is the floor of acceptability: the degraded path must never be *wider* than the window the
> finding was filed against. The trade 6a's comment already names — "a drive longer than
> MAX_SCAN_HOURS without a 180 s stop is not recorded" — is the right trade and tightening the
> constant only sharpens it; against that, an overheat demo currently makes the rollup permanently
> read a 12-hour window.
>
> **Required 6b:** export the realised scan width. The read-path cost is now a function of
> `now() - rollup_state.watermark`, a value **nothing observes** — no metric, no panel, no log line.
> B-104's verify step changes from "EXPLAIN the statement" to "graph `now() - watermark`", and
> without that gauge the clamped branch above is indistinguishable from the healthy one from outside.
> One `Gauge` set in `rollup.run()` next to `PASSES`.

### Revised read-path wall — the number for the cost analysis and the curve

Three terms made up B-104's 500-vehicle wall. Post-wave:

**(a) Rollup — fixed.** ~8,500 vehicles healthy, ~535 clamped (above).

**(b) `FLEET`/`SUMMARY` — fixed, ~20×.** `queries.py:60` replaces the 15-minute literal with
`make_interval(secs => stale_s)` and `stale_after_seconds: 45`, so the window is **45 s, not 900 s**.
At 50 cars that is 22,500 rows per call instead of 450,000, and 2 h chunks cut the chunk span the
`DISTINCT ON` filter crosses by 12×. `max_window_hours` 24 → 6 and a real `statement_timeout` (set as
a libpq connection option) bound `SERIES`. The crossing moves ~20× in N, to **~1,000–10,000 vehicles**
per open tab. Not the wall.

> **Correction to my own Phase 1 numbers, for the record.** B-104 said `FLEET` runs "on a 2 s poll
> per open tab" and recommended "the UI poll 2 s → 5 s". `app.js:30` is `POLL_MS = 5000` **at HEAD and
> before this wave** — it was always 5 s. My (b) term was 2.5× too pessimistic and that line of the
> fix was already done. Likewise B-114 recorded fleet-api's pool as 8; it was **4**, and this wave
> raises it to **10** (`settings.py:30-34`), which with a 5 s `db_pool_timeout_s` is defensible on the
> read path but pushes the uncoordinated connection budget to 36/50 — see Required 3b.

**(c) Grafana — UNTOUCHED, and therefore now the binding term.** `deploy/grafana/**` has no changes in
this wave. `fleet-overview.json:10` is still `"refresh": "5s"`, 8 panels still read raw `readings`, and
**nothing anywhere reads `readings_1m` or `readings_1h`** — I grepped every `.py`/`.json`/`.yaml`/`.js`
outside `review/` and `tests/`: the only hit is a comment in `fleet-api/app/settings.py:105` saying
"raise it again once §5.2's `readings_1m`…". 004 creates both aggregates and no consumer exists. The
5-minute `count(*)` alone is 10 N × 300 rows / 5 s = **600 N rows/s** — 30,000/s at 50 vehicles,
**300,000/s at 500** from one browser tab, against B1's measured `shared_buffers = 1GB`. And per
B-106 that dashboard is reachable without the tunnel, so "one tab" is not a bound.

**Revised figure, stated the way it should go into the curve:**

* At 50 vehicles the read path now touches **~100× the write path's rows/s** (≈3,000 + 4,500 + 42,000
  against 500), down from B-104's ~600×. **The dominant term is no longer the rollup; it is the
  dashboard.**
* **The system-level read-path wall has not moved: it is still ~500 vehicles.** What changed is *which*
  query owns it. B-104 attributed the 500-vehicle wall to "fixed-interval O(N) rescans" plural; after
  this wave the rollup's and `FLEET`'s crossings have moved out to ~8,500 and ~1,000–10,000, and
  Grafana's has not moved at all. **The 500-vehicle entry's binding constraint must be rewritten as
  "the Grafana dashboard's eight raw-`readings` panels at a 5 s refresh".**
* **Two conditions, both outstanding, move it to ~5,000:** (1) Required 6a (or the healthy-watermark
  branch holding, which a single overheat demo defeats); and (2) the dashboard panels and `SERIES`
  repointed at `readings_1m`, which 004 now makes possible and which no fixer owns yet. With both, the
  binding read term lands at ~8,500 and the first real wall becomes **B-113's single-writer
  commits/s wall at 5,000** — i.e. the curve's shape changes from "read-path wall at 500" to
  "write-path wall at 5,000", the 10× B-104 predicted. **One of the two landed. The 10× is not yet
  banked, and the remaining half is a 3-line JSON change plus repointing panels — still the
  highest-leverage work in the review.**
* **Unrelated to the read path but material to the same cost analysis: 004 removes B-102's node
  filesystem wall.** Compression after 24 h + 7-day raw retention + the two aggregates put steady-state
  storage at ~4.2 GB raw (1 day hot + 6 days at ~15×) + ~4.5 GB `readings_1m` (90 d) + ~0.3 GB
  `readings_1h` (365 d) ≈ **~9–10 GB bounded**, against a 20Gi PVC and state-1's 100 GB. B-104's and
  B-102's "state-1's root filesystem fills at day 12–14, taking database, buffer and every backup
  together" **no longer applies** once 004 is applied. The 50-vehicle curve entry's "breaks first"
  line needs rewriting, and the marginal-cost lever I called out at the top of the curve (retention,
  $0.42 → $0.04/vehicle/mo of hot storage) is now **realised, not recommended**. B-101 (backup on the
  same disk) and B-103 (JetStream's 4 GiB, `nats.yaml` untouched) are unaffected.

---

## Summary of required changes

| # | Required | Where | Size |
|---|---|---|---|
| 1 | `max_connections`/`max_requests` 64 → **24**; keep `max_pending_requests: 32`; update the test | `deploy/envoy/envoy.yaml:252-255`, `tests/unit/test_envoy_config.py:212-238` | 3 lines |
| 2 | §6 text: the breaker bounds concurrency not rate; residual is a fleet-wide 503 DoS from one device; recommend a per-`vehicle_id` bucket **in ingest**, not `local_ratelimit` | REPORT.md §6 | prose |
| 3a | Export `info.num_ack_pending` as a second gauge | `stream-processor/app/main.py:349-355` | 3 lines |
| 3b | Land `PROCESSOR_DB_POOL_MAX=2` in **this** wave, not after | `deploy/k8s/base/processor.yaml` | 2 lines |
| 3c | Correct the budget comment: ~8 h under `ack_wait`, bounded by stream **bytes** (~4 h), not 24 h `max_age` | `stream-processor/app/settings.py:36-39` | comment |
| 4 | — discharged by item 1 | — | — |
| 6a | Per-vehicle watermark, **or** `MAX_SCAN_HOURS` 12 → **2** (≤6 at the absolute worst) | `stream-processor/app/rollup.py:40` | 1 line |
| 6b | Export `now() - rollup_state.watermark` as a gauge | `stream-processor/app/rollup.py` | 4 lines |

## Could not assess

* Whether KEDA 2.16.1's `nats-jetstream` scaler reads `num_pending` alone or
  `num_pending + num_ack_pending`. The verdict in item 3 holds either way (both rise during loss); the
  distinction only changes by how much. Needs one live `kubectl get hpa`-class observation, like
  B-106's reachability.
* Every row-cost figure in item 6 is modelled from the repo (index shapes, chunk interval, the drive
  cycle's duty cycle) plus A2's and B1's Phase 1 measurements. No database was started and no
  `EXPLAIN` was run. The assumptions most worth measuring, in order: the realised
  `now() - rollup_state.watermark` at 50 cars with and without an overheat sim (sets the whole of item
  6); warm index tuple+probe throughput (sets the two N figures); and Grafana's actual per-refresh
  `shared_read` (sets the revised wall).
* The 200× backfill burst in item 5 is arithmetic, not a measurement. The demo in §8.2 would confirm
  it in ten seconds of `sim_posts_total` rate.

---
---

# Round 2 — partial re-review: items 1, 4, 5 and the new downstream connection cap

Items 3 and 6 held at the lead's instruction pending F2's blocking TRIPS fix. Nothing below revises
them. Guardrails as before; read-only git, no cluster writes, `make-ca.sh` not run.

Diffs re-read: `deploy/envoy/envoy.yaml:26-62` (overload manager), `:280-335` (invariant + breaker),
`services/vehicle-sim/app/main.py:336-360` (pacing), `tests/unit/test_envoy_config.py:225-305`,
`services/stream-processor/app/main.py:243-247` (`executemany`).

## Item 1 — B-110, re-verified → APPROVE

`max_connections: 24`, `max_requests: 24`, `max_pending_requests: 32`, no `retry_policy`,
`test_envoy_config.py:230-231` pins the pair and `:245-253` parses `INGEST_LIMIT_CONCURRENCY:-32`
out of the Dockerfile and asserts `max_connections < limit - 2`. **The shape is what B-110 asked for
and the invariant is now mechanical rather than remembered, which is better than what I specified.**

**A1's correction strengthens the fix and I am adopting it.** My round-1 arithmetic assumed
`--limit-concurrency` gated *in-flight requests*; A1 found it gates **open connections**
(`httptools_impl.py:264`). That matters in my favour and makes the edit more necessary, not less:
Envoy's upstream HTTP/1.1 pool holds connections **idle** after a request completes, so under
connection-gating the pool's high-water mark is permanent — slots are never returned between bursts
the way in-flight accounting would return them. Under my original reading a draining pool would have
released headroom; under the real semantics it does not. `24 < 32 - 2` therefore has to hold as a
steady-state property, which is exactly how the test now enforces it. A1's readiness-failure path
(~15 s to empty the NodePort endpoint list, device gets a TCP reset rather than a 503) is a worse
symptom than the restart I described and arrives sooner. Same edit closes both.

**On `max_pending_requests: 32` against `max_requests: 24` — coherent, keep it.** The two measure
different things and the queue being larger than the admitted set is the intended shape: 24 admitted
+ 32 queued = 56 request slots, and request 57 gets the clean 503 + `response_flags: UO`. It is also
now *reachable*, which it was not at 64/32: the downstream cap admits 64 connections each holding at
most one in-flight request (HTTP/1.1, no pipelining, and the sim is serial), so up to 40 requests want
to queue and 32 of them fit. The ordering across all four valves is correct and complete:

```
24 admitted  <  56 breaker shed (503 UO)  <  64 connection cap  <  30 uvicorn headroom (32-2)
```

My round-1 recommendation to drop the queue to 8 stands as a *recommendation only* and is now weaker:
at 24 admitted a full queue adds 32/24 x 5 = 6.7 s in the 5 s-publish case, under the device's own
10 s timeout. Not worth a change on its own; revisit when §9's p99 is next defended.

## Item 4 — discharged → APPROVE, no probe changes wanted

Confirmed discharged by item 1's edit, and more cleanly than I expected now that the gate is on
connections: Envoy's upstream pool cannot exceed 24, so uvicorn's connection count is bounded at
24 + 2 exec probes + 1 scrape = **27 of 32, with 5 slots permanently free**, as a structural property
rather than a load-dependent one. **I want no `failureThreshold` change and no accepted-risk note.**
`failureThreshold: 6` would have traded a restart for a 60 s blind spot and is now unnecessary.

For the record, the mechanism I described in round 1 was right about the outcome and wrong about the
path: the probes fail not because 32 in-flight slots are busy but because 32 *connections* are open,
which a flood reaches sooner and holds longer. Both readings produce "the probe is refused under
flood"; A1's is the correct one and the file's comment at `:296-322` states it accurately.

## New — `max_active_downstream_connections: 64` → APPROVE, with a curve note

F1's derivation is sound and I have re-checked both ends of the window.

**Floor = 57.** The cap must exceed `max_requests + max_pending_requests` = 56 or connection refusal
becomes the first valve and the diagnosable 503/`UO` path never engages. `test_envoy_config.py:276-286`
enforces it. This is the same inverted-ordering defect as item 1 one layer out, and catching it before
it shipped is the right call.

**Ceiling = 94**, and it is a *worst-case-under-attack* figure, not a steady-state one: the Buffer
filter holds a body only as large as the body actually sent, and a real 500-reading batch is ~40 KB
(500 readings x ~75 B of JSON + up to 64 DTCs + envelope), not 1 MiB. So 50 legitimate connections
cost ~2 MiB, not 50 MiB. The 94 ceiling is reached only by a peer deliberately sending 1 MiB bodies —
which means **the connection cap and the Buffer filter's `max_request_bytes` multiply, and the
product is what the 192Mi limit has to cover.** That is the lever the §6 sensitivity note is missing.

**Is 64 right? Yes, for this deployment.** Legitimate demand on one pod is 50 device connections
(one persistent connection per sim, each holding one in-flight POST) + 1 Prometheus scrape + the 2
kubelet `tcpSocket` probes on 8443 = **53**. Margin 11. The cap binds on legitimate traffic at
**N ≈ 61** in the single-pod case, which is F1's "roughly 60" confirmed. 64 sits 14% above legitimate
demand and 32% below the memory ceiling, and the pessimistic 2 MiB/connection reading still lands at
178 MiB of 192 MiB without an OOMKill. Nothing in the 57..94 window is better.

**The sizing case is a PDB artefact, and that is the real finding.** 53 is only the demand because the
whole fleet can land on one pod: `replicas: 2` with `minAvailable: 1` permits a drain, a rollout or a
node loss to leave one serving pod, and B-107's single-address SAN list means there is nowhere else
for the fleet to go. **So this cap is sized for a degraded topology that exists because of B-107 and
B-108, not because of the device count.** Fix those and the sizing case becomes N/3 rather than N.

### Scaling sensitivity — what the curve says, and when this number moves

Demand on the survivor is `N / pods_serving + 3`, worst case `pods_serving = 1`. Memory required is
`cap x max_request_bytes + 50 MiB` idle, held at <= 75% of the container limit.

| N | survivor connections | required cap | at 1 MiB bodies | at 128 KiB bodies |
|---|---|---|---|---|
| **50** | 53 | **64** | 192Mi OK (114 MiB, 59%) | 192Mi OK (58 MiB) |
| **500** | 503 | ~520 | **768Mi–1Gi** (570 MiB) | **192Mi OK** (115 MiB) |
| **5,000** | 1,250 (4 pods behind an NLB) | ~1,300 | 1.5–2Gi | 256Mi |
| **50,000** | — | — | — | per-pod fleet sharding; the cap stops being the lever |

**My recommendation for §6 is therefore not "raise the cap and the limit together" — it is to lower
`max_request_bytes` from 1 MiB to 128 KiB.** That is ~3.2x the largest legitimate body (~40 KB),
still far below NATS' 1 MiB `max_payload` (the number 1 MiB was chosen from), and it preserves every
word of A-003's argument: still a proxy-side cap, still above every real batch, still enforced in both
environments. It raises the connection ceiling from 94 to ~750 **at the current 192Mi limit**, which
takes the single-pod sizing case past 500 vehicles with no memory change and removes the coupling
between the cap and the limit entirely. One number, and it is in the cheaper file.

**On process-global and the metrics scrape — real, correctly prioritised, and not fixable here.** The
monitor is `global_downstream_max_connections` by construction, so there is no per-listener form and
the 9100 scrape genuinely competes with 30443. Three mitigations, in the order I would take them:

1. **Accept it, and note what already bounds it.** `request_headers_timeout: 5s` and
   `request_timeout: 10s` (A-003/A-011) mean a *slow* flood cannot park 64 idle connections — each
   has to keep sending or be closed. Only a fast flood can crowd out the scrape, and it must hold >63
   concurrent connections to do so, against 53 legitimate.
2. **Make the symptom alertable when B-207 lands.** A crowded-out scrape is a *missing* sample, and
   missing samples are invisible to every threshold alert. `absent()` / `up == 0` on the ingest target
   is the only thing that converts this from silent to visible, and it belongs in the B-207 batch with
   the rest of the alerting. This is the actual answer to the sensitivity: you cannot protect the
   scrape inside a process-global cap, so you alert on its absence.
3. Do **not** split the metrics listener into its own Envoy process to dodge this. It would double the
   sidecar count and the idle RSS to protect a 15 s scrape, and `/metrics` routing through the same
   process is what keeps ingest-api's loopback metrics reachable at all.

**Verdict: 64 approved as shipped.** §6 should carry the `max_request_bytes` recommendation and the
`absent()` alert rather than a "move both numbers together" note, and should attribute the sizing case
to B-107/B-108.

## Item 5 — closing the value `4`

**The pacing fix is right and I am withdrawing my first recommendation as satisfied.** Pacing on
`batch_seconds` rather than `1/sample_hz` is the correct denominator: it makes the knob a rate someone
can state, the coupling to a sampling constant is gone, and the comment at `main.py:345-358` is
accurate including the observation that a 0.1 s sleep across a 40-chunk drain was a smoothing delay
rather than a rate limit. Also confirmed: the `and forwarder.buffer` guard on the pacing branch means
steady state never pauses (one 20-reading chunk empties the buffer, so `sent >= cap` is true but the
buffer is empty), so **no value of this constant can add latency to the §9 SLO.** That is what makes
the constant free to choose on recovery grounds alone.

### Closing my second recommendation: `4` is not derivable, and the derivable value is `1`

Offered fleet load during a backfill, at 50 sims, `batch_seconds = 2`,
`max_readings_per_batch = 500`, as a function of B = `max_batches_per_flush`:

| | steady state | backfill at B | at B=4 | at B=1 |
|---|---|---|---|---|
| POSTs/s | 25 | 25 B | 100 (**4x**) | 25 (**1x**) |
| NATS msg/s | 25 | 25 B | 100 | 25 |
| DB rows/s | 500 | 12,500 B | **50,000 (100x)** | 12,500 (25x) |
| full-buffer drain | — | 80/B s | ~20 s | ~83 s |

Two things fall out that the comment's "100x steady state" does not say:

1. **50,000 rows/s is, to the row, the 5,000-vehicle write load from my own scaling curve** — the
   point the curve describes as "the single writer cannot keep up at all; lag grows monotonically,
   KEDA pins to 6". B=4 presents that load to a 50-vehicle deployment on every recovery.
2. **The processor cannot absorb it, so the burst is not removed — it is relocated into the broker.**
   `main.py:243` is `cur.executemany(INSERT_READINGS, rows)`, so a 500-reading backfill batch is ~25x
   the work of a 20-reading steady batch: per-replica capacity during a backfill is ~40 msg/s, not
   B-113's ~200. At 100 msg/s offered against `minReplicaCount: 1`, one replica is 2.5x oversubscribed,
   and KEDA needs `pollingInterval: 15` plus HPA stabilisation (~1–2 min) to reach 6 — by which time
   the 20 s drain is over. So JetStream absorbs it: 50 sims x 40 chunks x ~35 KB = **70 MB**, 11% of
   B-103's ~0.6 GiB headroom. Harmless, but it is not what the comment claims, and the total is
   **independent of B** — B only sets how fast the 70 MB arrives.

So no hard constraint pins B: every value from 1 to 40 completes end-to-end, which is precisely why
4 reads as undiscoverable. The constraint has to come from a principle, and there is a good one
available:

> **The device's request rate should be invariant to its backlog.** At B=1 the forwarder makes exactly
> one POST per `batch_seconds` whether it is healthy or recovering — 25 POSTs/s fleet-wide either way.
> The backlog is then drained by making each request *fatter* (20 readings to 500, already capped by
> the `max_readings_per_batch` contract), not by making requests *more frequent*. Nothing anywhere in
> the pipeline — ingest replicas, the 24/32 breaker, the 64-connection cap, KEDA's floor — has to be
> provisioned for recovery beyond what steady state already provisions. That is the strongest
> available statement that recovery cannot re-trigger L0, and it is checkable in one line of
> `rate(sim_posts_total[1m])`: the curve is flat across the outage and the backfill.

The residual 25x row rate at B=1 is unavoidable — it is the arithmetic of batching, it is absorbed by
per-transaction efficiency, and 12,500 rows/s is the 1,250-vehicle write load rather than the
5,000-vehicle one.

**Answer to the lead: replace 4 with 1.** Drain time for a full 20,000-reading buffer is
20,000 / (500 − 20 per 2 s) = ~83 s per sim, and ~75 s for a real 30-minute outage — inside §8.2's
`kill nats` drill and §15's "lag drains" criterion by a wide margin, and it degrades gracefully if
B-113's `SIM_BATCH_SECONDS: 10` is ever taken (~7.5 min). It is a one-character change to the constant
and the comment, and the comment can then state a derivation rather than a measurement.

**If 83 s is judged too slow to demo, `2` is the compromise** — 41 s, 2x the steady request rate,
25,000 rows/s = the 2,500-vehicle write load. **I would not go past 2.** 4's only honest defence is
"the largest value still inside one replica's message-rate capacity for *steady-sized* batches", and
the backfill is by definition not in that regime.

## Round 2 required changes

| # | Required | Where | Size |
|---|---|---|---|
| 5 | `max_batches_per_flush` 4 → **1** (2 if the lead wants a faster demo); comment restated as the derivation above | `services/vehicle-sim/app/settings.py:66`, `main.py:345-358` | 1 char + comment |
| new | §6: recommend `max_request_bytes` 1 MiB → **128 KiB** as the lever that decouples the connection cap from the 192Mi limit (ceiling 94 → ~750), **not** "move both numbers together" | REPORT.md §6 | prose |
| new | §6: `absent()`/`up == 0` alert on the ingest scrape target, in the B-207 batch — the only remedy for process-global crowd-out | REPORT.md §6 / B-207 | prose |
| new | §6: attribute the connection cap's sizing case to **B-107 + B-108** (the fleet can land on one pod), not to the device count | REPORT.md §6 | prose |

Items 1 and 4: **no further changes.** Both approved as shipped.
