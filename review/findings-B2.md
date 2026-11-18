# findings-B2 — bottlenecks, SPOFs, backpressure chain, scaling curve

Reviewer B2. Owns topology, SPOFs, synchronous hops, throughput limits, PV choices, autoscaler
*signal* correctness, ingress design, and the scaling curve. Rendered `overlays/fabric` offline (47
resources, matches baseline) to confirm the nodeSelector/storageClass/replica matrix.

## CRITICAL

### B-101 — the backup PVC binds on the same node and disk as the database it backs up
`deploy/k8s/base/pg-backup.yaml:9-17` + `overlays/fabric/placement.yaml:122-134` +
`overlays/fabric/kustomization.yaml:57-63`

The 20Gi pg-backup PVC is `local-path` and its CronJob is pinned `tier: state`, so local-path's
`WaitForFirstConsumer` binds it **on state-1** — the same physical disk and the same node as the
database. Plan §10 and `pg-backup.yaml:3-7` both state the entire recovery story is "a node loss on
state-1 means restore from the pg-backup CronJob." **The backup is on state-1.** The one failure mode
the CronJob exists to cover is the one that destroys every copy of it simultaneously. The documented
RPO is not 24 h, it is ∞. Compounding: the PV's `nodeAffinity` means a lost state-1 leaves
`timescaledb-0` **Pending**, not rescheduled, so there is no degraded-but-running path either.

**Fix:** send the dump off-node. Minimum: patch the pg-backup PVC in `overlays/fabric` to bind on a
`tier: pipeline` node and drop the CronJob's `tier: state` nodeSelector — it costs one network hop
for a nightly `pg_dump -h timescaledb`, which is the trade `pg-backup.yaml:122` declines for the
wrong reason. Correct: `pg_dump | aws s3 cp -` or a second `rsync` step to cp-1. Either is <10 lines.

**Verify:** `kubectl get pv -o custom-columns=NAME:.metadata.name,NODE:.spec.nodeAffinity.required.
nodeSelectorTerms[0].matchExpressions[0].values` and confirm all three PVs name the same node; then
rehearse §11 P8's restore drill **with state-1 stopped** rather than with the database dropped — the
current drill passes because it never removes the node.

## HIGH

### B-102 — `local-path` enforces no capacity, so §6.4's clean-failure model cannot occur
`timescaledb.yaml:143` + `nats.yaml:123` + `pg-backup.yaml:17` via `overlays/fabric/kustomization.yaml:43-63`

All three PVCs use `local-path`, which is a hostPath bind-mount with no capacity enforcement (no XFS
project quotas by default), so 20Gi + 5Gi + 20Gi are **advisory numbers** against state-1's single
100 GB filesystem. §6.4 reasons about a clean failure — "20Gi … roughly five days before the database
wedges." That failure cannot happen. With no quota the hypertable grows past 20Gi into free space and
the real wall is the node root filesystem at ~100 GB, reached at 50 cars in **~12–14 days** (3.0 GB/day
readings + 3.4 GiB steady-state JetStream + up to 7 nightly dumps). When it is reached the victim is
not one PVC: it is containerd, the kubelet, NATS, Postgres and every backup **at once**, and
Postgres's failure under a full filesystem is a PANIC, not a clean out-of-space error. The blast
radius is one node, not one volume — and the plan's accepted SPOF was accepted on the assumption that
the *data* was at risk, not the node.

**Fix:** (1) add the compression + retention policies §5.2 specifies and `001_init.sql` omits (A2's
A-106); (2) alert on **node** `filesystem_avail_bytes` on state-1, not on PVC utilisation — the PVC
metric is meaningless on local-path; (3) move pg-backup off-node per B-101, removing a third of the
demand. If quotas are wanted, local-path supports them only on XFS with `prjquota`; simpler to size
the node for the sum and alert on the node.

**Verify:** `kubectl exec timescaledb-0 -- df -h /var/lib/postgresql/data` reports state-1's full
100 GB rather than 20Gi. **That single command refutes the §6.4 capacity model.**

### B-103 — `DiscardPolicy.OLD` + `max_bytes` makes the replay window collapse as 1/N
`services/ingest-api/app/main.py:56-66` + `settings.py:26-27` + `nats.yaml:121-123`

At the cap JetStream deletes the oldest messages **whether or not any consumer has acked them**, while
`publish()` keeps succeeding and ingest keeps returning 202. A full stream never refuses a write, so
ingest's 503 path is unreachable for the "buffer full" case — it fires only for "buffer unreachable."
Three arithmetic consequences: (a) the claim at §6.2 and `nats.yaml:121-123` that 5Gi against 4GB is
"deliberate headroom, not a coincidence" is a **15% margin**, not headroom — at 50 cars steady state
the stream holds 24 h × 25 msg/s × ~1.7 KB = **3.4 GiB of 4 GiB with zero backlog**; (b) above
**~58 vehicles** `max_bytes` binds before `max_age`, and the replay window then collapses as
**5.05×10⁶/N seconds** — 2.8 h at 500, 17 min at 5,000, 1.7 min at 50,000: the buffer's whole purpose
is surviving a database outage, and its capacity to do so shrinks inversely with the fleet it is
buffering; (c) §8.2's load-test SLO "no DLQ messages" is **unfalsifiable** — no DLQ stream exists
anywhere despite §6.2:327, and a metric that is structurally always zero passes every test.

**Fix:** (1) `discard=DiscardPolicy.NEW` so a full stream **rejects** the publish, turning ingest's
existing 503 + `Retry-After` into real end-to-end backpressure — **a one-token change at
`main.py:65` and the single highest-value line in this review**; (2) raise `max_bytes` to the PVC's
real limit and size the PVC against *the outage window you want* rather than a number chosen first
(at 500 vehicles a 4-hour window needs 6 GiB); (3) add the DLQ or delete the claim from §6.2 and §8.2.
**(A1 owns the publisher-side fix as A-006; A2 owns the consumer/DLQ side as A-101.)**

**Verify:** compare `state.bytes` against `config.max_bytes` at 50 cars with the processor stopped for
an hour; separately confirm `num_pending` **decreases** while the processor is down — that decrease
is the loss, and nothing else reports it.

### B-104 — three fixed-interval O(N) rescans are the binding constraint at the project's own 50-car target
`stream-processor/app/rollup.py:80-86` + `fleet-api/app/queries.py:41-47` +
`deploy/grafana/dashboards/fleet-overview.json` (`refresh: 5s`)

The write stream at 50 cars is 500 rows/s. Against it: (a) TRIPS reads **43–86 M rows every 60 s**
(A2's measurement) — a 3–6 GB disk read against ~2.5 GB shared_buffers, i.e. 50–100 MB/s sustained on
state-1's shared spindle **and a complete eviction of the hot `readings_pk` leaves the writers need,
every minute**; (b) `FLEET` sorts a 15-minute × N window (~450k rows at 50 cars) on a 2 s poll per
open tab, where the service's own staleness threshold is 45 s — 20× the data it needs; (c) Grafana
refreshes 8 panels against raw `readings` every 5 s, including a 5-minute `count(*)` (150k rows) and a
2-minute `count(DISTINCT vehicle_id)` (60k rows). **Summed, the read path touches roughly 600× the
rows per second that the write path writes**, all three scaling linearly in N while sharing one
instance, one buffer cache and one disk with the writer. There is no read replica and the topology has
nowhere to put one (RWO). Each of (a)(b)(c) crosses its own interval between ~50 and ~700 vehicles, so
**the 500-vehicle curve point is a read-path wall, not a write-path wall.**

**Fix (topology conclusions mine; the SQL belongs to A2/A3):** (1) the three §5.2 policies are not
optional performance work — they are what makes a read replica unnecessary at 500 vehicles, and every
panel and `FLEET` should read `readings_1m`, not `readings`; (2) `chunk_time_interval` 1 day → 1 hour,
the lever that makes chunk exclusion do anything for a 15-minute or 6-hour window (**note it does NOT
reduce the hot-leaf working set in the curve below — that is 10N pages regardless of chunking**);
(3) `refresh: 5s` → `30s` and the UI poll 2 s → 5 s; (4) budget a read replica from 5,000 vehicles on,
which is architectural because it requires leaving local-path/RWO.

**Verify:** `EXPLAIN (ANALYZE, BUFFERS)` each statement at 50 cars and record `shared_read`; then
`pg_stat_database.blks_read` before and after one rollup pass — if it moves by gigabytes the
cache-thrash loop is real. Also `temp_bytes` for the `FLEET` sort spill.

### B-105 — the buffer writes to the disk the database is waiting on (P-1)
`overlays/fabric/placement.yaml:98-119` + `nats.yaml:114-123` + `timescaledb.yaml:132-143`

`nats` (5Gi, JetStream FILE store) and `timescaledb` (20Gi, WAL + heap + indexes) are both pinned
`tier: state`, both on `local-path`, i.e. the same physical filesystem. **The feedback is positive and
undamped:** DB write latency rises → the processor's serial consume loop slows 1:1 → messages go
unacked → JetStream retains more and its file store does more IO and holds more blocks on state-1 →
the DB's reads and WAL fsyncs queue behind that IO → latency rises further. The only brake is
`max_ack_pending: 2000`, which bounds the *rate* of amplification but not the retained volume (the
stream keeps growing from the ingest side regardless). Neither pod has a CPU limit, so on state-1's
4 cores Postgres and NATS can starve each other outright; requests reserve only 600m of 4,000m. The
ingress-nginx DaemonSet (B-112) lands a third IO consumer there. **§10's acceptance of a single-node
data tier was an *availability* trade — "the redundancy story is JetStream replay" — and co-locating
the two makes that story circular: the replay buffer degrades in proportion to the degradation it
exists to survive.**

**Fix:** move `nats` to `tier: pipeline` — delete `placement.yaml:98-107` and let it land on
worker-1/worker-2 (4 vCPU / 8 GB each, currently ~6 small pods). **Dollar cost on FABRIC: zero** —
the node already exists and is idle. On EKS: $62/mo dedicated, or $0 co-tenanted. **Trades away,
honestly:** (1) it doubles the number of nodes whose individual loss causes an outage, from one to
two — but halves the number whose loss destroys the buffer *and* the database simultaneously, from one
to zero, and since the buffer exists specifically to survive the database's failure, that is the
correct direction; (2) the processor→NATS hop becomes same-node (processor is already `tier:
pipeline`), so **the hop that matters gets faster**, and ingest→NATS becomes cross-node, which at
25–250 msg/s is noise; (3) you lose the ability to snapshot both volumes together, which is not a
capability this project has. Also add `podAntiAffinity` so nats does not co-locate with the processor
replicas it feeds.

**Verify:** nats and timescaledb report different nodes; reproduce the loop before the change with
`iostat -x 1` on state-1 while the processor is paused 10 minutes and watch `await` rise with the
backlog.

### B-106 — ESCALATED from ACCEPTED-RISK: two accepted risks rest on a premise nothing enforces
`deploy/k8s/base/ingress.yaml:40-82` (no `spec.tls`) + `overlays/fabric/ingress-nginx-nodeport.yaml:30-45`
+ `deploy/fabric/fleetctl.py:55`

`grafana.yaml:56-57` accepts anonymous Admin because "the cluster is only reachable through the
bastion tunnel"; `fleet-api/app/settings.py:36` accepts `allow_dev_identity` for "the same gap". But
the controller is a **DaemonSet** with `hostPort` disabled and `type: NodePort`, so 30080 listens on
**all five** nodes' FABNetv4 addresses on a routed testbed dataplane, while the tunnel
(`fleetctl.py:1205`) only forwards **cp-1's loopback**. The premise is a statement about one access
path, not a property of the listener. Anyone with a route to the slice's FABNetv4 subnet reaches
`/grafana` as Admin and `/api` as `admin` without the tunnel. Grafana Admin plus a Postgres datasource
is arbitrary SQL, and that datasource connects as the **table-owning** role — read, write and DDL on
the whole schema. **Escalating because the rubric's test is whether the documented remediation is
sufficient: here the remediation is not deferred to P3, it is assumed already in place and is not.**

**Fix (none of which waits for Keycloak):** (1) bind the published surface to the tunnel rather than
the dataplane — add `controller.service.externalIPs`, or on RKE2 simplest, a host firewall rule on
each node allowing 30080/30444 only from `127.0.0.1` (the tunnel terminates on the node, so loopback
suffices and nothing else breaks); (2) `GF_AUTH_ANONYMOUS_ORG_ROLE: Viewer` — the Stage 0 criterion
needs a panel to render, not Admin; (3) add `spec.tls` with the project CA so the tunnelled hop is not
plaintext in-cluster. **B3 owns the Grafana and RBAC fields (B-201); what I own and assert is that the
*topology* does not deliver the isolation both accepted risks are priced against.**

**Verify:** from a second slice node, `curl http://<other-node-FABNETv4>:30080/grafana/api/health` and
`/api/v1/summary`. **I could not run this — no FABRIC access under the guardrails — so treat it as the
one claim here needing a live check before it is written up as fact.** Statically, the DaemonSet,
NodePort and routed subnet are all three in the repo.

### B-107 — the entire device path terminates on one node and one IP, welded by a certificate SAN list
`overlays/fabric/placement.yaml:12-21` + `site.yaml:45, 70-72` + `ingest.yaml:21-29, 206-207`

ingest is pinned `tier: edge` = edge-1 (2 vCPU / 4 GB); the sims dial
`https://EDGE1_ADDR:30443`; and the server certificate's SAN list contains **exactly one node
address**. NodePort 30443 is open on all five nodes, so the *platform* offers a failover path and
**the certificate forbids it.** Losing edge-1 is a total ingestion outage that cannot be worked around
by repointing the fleet, because hostname verification against the SAN list fails — recovery requires
reissuing the Certificate and restarting every device. The PDB protects against a drain and not a node
loss (B1's B-003), and `maxReplicas: 4` adds replicas to a node with 2 cores so replicas 3 and 4
subdivide capacity rather than adding it (B-108). **This is a second single point of failure, on the
ingress side, that §10 does not enumerate alongside the data tier — and unlike the data tier it is not
inherent: it is the consequence of a SAN list.**

**Fix:** (1) add every node's FABNetv4 address, or the slice subnet's service name, to
`site.yaml:70-72` — `fleetctl.py` already discovers `NODE_CIDR`, so it can template all five as
cheaply as one; (2) replace the hard `nodeSelector` with `nodeAffinity preferredDuringScheduling` so
ingest survives edge-1 and merely prefers it; (3) give the sims a comma-separated endpoint list or a
DNS name with multiple A records. **The security argument for the edge tier (`placement.yaml:48-53`)
is about not putting browser services there, and is unaffected by letting ingest also run elsewhere.**

**Verify:** `openssl s_client -connect <worker-1-addr>:30443` shows the hostname-verification failure
against a listener that is otherwise serving correctly. That one command is the whole finding.

## MEDIUM

- **B-108** `ingest.yaml:195-214` + `ingest-api/app/main.py:156-163` — **P-4, and worse than claimed.**
  The HPA scales on CPU at 70%, but under the failure mode that matters ingest is blocked on
  `await _js.publish(..., timeout=5)` — an asyncio IO wait consuming no CPU — so **the signal falls as
  the problem worsens** and the autoscaler is quietest exactly when needed. Verifying it surfaced a
  second defect: the trigger is 70% × **50m** = 35m per replica, so at ~1 ms CPU/POST the HPA ratchets
  2→4 between N≈140 and N≈280 and is then permanently maxed, at **140m of edge-1's 2,000m — 7% of the
  node it is pinned to.** Its entire dynamic range ends an order of magnitude below the first curve
  point past the project's target. Both defects point the same way: ingest has no scalable constraint;
  its constraint is NATS, which is `replicas: 1`. **Fix:** ingest does not need an autoscaler, it
  needs a bounded queue (B-110) and a correctly sized fixed replica count — keep `replicas: 2` for
  availability and delete the HPA, or retarget it at `ingest_publish_duration_seconds` p95, already
  exported at `main.py:33-35`. If the HPA stays, set the CPU request to measured steady-state (~12m at
  50 cars, not 50m) so 70% means something, and raise `maxReplicas` to the node's real capacity (~15)
  — otherwise the object documents a scaling story it cannot perform. **B-107's node pin must be
  relaxed first, or any `maxReplicas` above ~4 is fiction.** **Verify:** hold 50 cars, record real
  millicores; then stop NATS and watch CPU *fall* while latency rises to the 5 s timeout — that
  inversion is P-4 in one observation.
- **B-109** `processor.yaml:86-110` + `settings.py:27` — the KEDA **signal/control** half of P-3 (B1
  owns the connection arithmetic). Beyond lag measuring the symptom rather than the constraint, the
  configuration conflates two different control problems onto one threshold. (1) **Honest assessment
  of what an autoscaler can contribute here at all:** the workload is 10 metrics × 1 Hz per vehicle
  *always* — no diurnal curve, no burst — so demand is constant by construction and the premise of
  autoscaling does not apply in steady state; the correct steady-state configuration is a fixed
  replica count. (2) **The one scenario where KEDA genuinely earns its keep is backlog drain after an
  outage**, and §15 already measured it: ~600k messages to zero in ~60 s at 6 replicas — a real 6×
  MTTR reduction. KEDA here is a recovery accelerator, not a capacity manager, **and those two jobs
  want opposite settings.** (3) As configured it does neither: `lagThreshold: 500` with
  `ceil(lag/threshold)` makes the intermediate counts unreachable in steady state (modelling residence
  time from §15's own datum, 2 replicas need ~625 vehicles, 6 need ~3,125 — but one replica saturates
  first per B-113, so the controller only ever occupies 1 and 6). (4) `minReplicaCount: 1` guarantees
  **zero steady-state headroom**, so any transient — a checkpoint, a rollup pass, the 03:17 dump —
  builds a backlog requiring a scale-up that adds connections to the DB that caused it: a
  self-inflicted oscillator. **Fix:** separate the two jobs — `minReplicaCount` to the steady-state
  requirement (`ceil(N/400)`); **lower** `lagThreshold` to ~200 so the drain job reacts immediately;
  keep `cooldownPeriod: 300` (correct as written); and add the missing downstream term — a second
  Prometheus trigger on drain-rate shortfall, `rate(processor_rows_written_total[1m])` against
  `processor_consumer_pending`, both already exported. Drain-rate shortfall goes to zero when the DB
  is the constraint, so the loop self-stabilises instead of ratcheting.
- **B-110** `deploy/envoy/envoy.yaml:135-144, 63-65` + `ingest-api/app/main.py:162` — no
  `circuit_breakers` on the `ingest_api` cluster, so Envoy's defaults (1024 pending / 1024 requests)
  let ~1024 requests queue into one single-process uvicorn whose publish awaits up to 5 s. Against
  §9's SLO of p99 < 100 ms the worst case is 5 s by construction, and the sim's client timeout is 10 s
  — so some requests are answered to a socket the device has already abandoned, the device retries,
  and the retry joins the same queue. The route `timeout: 30s` set above the client's 10 s is the right
  instinct (a slow publish surfaces as the app's 503 rather than an Envoy 504) but with no concurrency
  cap **the queue, not the timeout, sets latency.** **Fix:** `circuit_breakers: {thresholds:
  [{priority: DEFAULT, max_pending_requests: 32, max_requests: 64, max_connections: 64}]}`. Envoy then
  returns 503 immediately on overflow — which the sim already treats as retryable with `Retry-After`
  honouring and jittered backoff, **so the device side needs no change at all.** Leave `retry_policy`
  absent (correct — retries here would amplify). **(A1 filed the broader listener-hardening set as
  A-011.)**
- **B-111** `overlays/fabric/placement.yaml:93-119` + `fleetctl.py:604` — state-1 is **labelled**
  `tier=state` but never **tainted**, so the data tier's isolation is enforced only by every other
  manifest remembering to pin itself elsewhere. This project argues explicitly and correctly for
  structural guarantees over conventions — `ingest.yaml:5-8` makes exactly that case about loopback
  binding ("a property of the network namespace, not a NetworkPolicy anyone has to maintain"). The data
  tier is the one place the same standard is not applied, and it is where B-105's IO contention makes
  it matter most: any future workload, any `kubectl run`, any DaemonSet (**one already does this** —
  B-112) lands on the node whose disk the pipeline's durability depends on. **Fix:** four lines — add
  `node-taint: ["tier=state:NoSchedule"]` to state-1's RKE2 agent config (`fleetctl.py:604` already
  writes `node-label` per tier, same code path) and a matching `tolerations` to the three data-tier
  pod templates. The nodeSelectors then become redundant-but-harmless documentation.
- **B-112** `overlays/fabric/ingress-nginx-nodeport.yaml:41-45` — `hostPort.enabled: false` with
  `kind: DaemonSet` puts a controller pod on **all five** nodes, including state-1 and edge-1 — the two
  with the least headroom and the two whose contention is load-bearing. The DaemonSet is justified as
  "ingress-nginx must be reachable on the node users tunnel to. Running it everywhere keeps that true
  regardless of which node that is" — but the tunnel target is **not variable**: `fleetctl.py:1205`
  forwards to cp-1 and only cp-1. So the stated benefit is not realised while the cost is: a third IO
  and CPU consumer on state-1 beside Postgres and JetStream, and a fourth pod on edge-1's 2 cores
  beside 2–4 ingest pods. NodePort traffic reaches a controller on any node through kube-proxy
  regardless of where it runs. **Fix:** keep the DaemonSet and add `controller.nodeSelector: {tier:
  pipeline}` plus a cp-1 replica (a DaemonSet with a nodeSelector is still a DaemonSet), or switch to
  a Deployment with `replicas: 2` and spread constraints over the pipeline tier.
- **B-113** `vehicle-sim.yaml:94-95` + `stream-processor/app/main.py:134-146` — the 2-second batch
  interval is a pure latency decision (§14 and the manifest comment are explicit: "a hard floor on
  end-to-end latency, not a throughput knob") but **its cost lands on the database's commit rate**, and
  nothing in the plan connects the two. One NATS message is one transaction is one WAL fsync, because
  the consume loop is serial — so per-replica throughput is 1/(transaction latency) regardless of
  `db_pool_max: 4`. At ~5 ms that is ~200 msg/s per replica, and msgs/s is N/2, so required replicas ≈
  **N/400** — 1 at 50, 2 at 500, **13 at 5,000 against a ceiling of 6**, 125 at 50,000. The batch
  interval sets the divisor: at 50,000 vehicles, 2 s batching demands 25,000 commits/s from one
  Postgres while 10 s demands 5,000, for 8 s more latency. **A direct SLO-for-dollars trade on the
  project's scarcest resource, currently made by a constant chosen for a different reason.** **Fix:**
  (1) make the consume loop concurrent — `asyncio.gather` over the fetched messages bounded by the
  pool, which raises per-replica throughput ~4× for free and is the change that makes `db_pool_max: 4`
  mean anything; (2) document `SIM_BATCH_SECONDS` as a capacity parameter, not just a latency one;
  (3) past 5,000 vehicles the per-row `INSERT … ON CONFLICT` must become `COPY` into a staging table
  plus one `INSERT … SELECT … ON CONFLICT`, decoupling rows/s from commits/s entirely.
- **B-114** `deploy/grafana/provisioning/datasources/timescaledb.yml:10-14` + `processor.yaml:94-95` +
  `fleet-api/app/settings.py:25` — the total connection budget is unbounded on the Grafana side and
  uncoordinated across the other three consumers. Known: processor 24, fleet-api 8, pg-backup 1,
  migrate 1 ≈ 34. **Grafana's datasource sets no `maxOpenConns`**, so its built-in default applies
  (100 in the 9.3+ line) — a refresh storm at `refresh: 5s` across 8 panels can open more connections
  on its own than every other consumer combined and exhaust `max_connections`, at which point **the
  processor cannot open a connection, every batch naks, and A2's 25 s budget starts running on data
  still in the buffer.** A read-path configuration becomes a write-path data-loss trigger, with one
  shared resource and no pooler between them. **Fix:** `jsonData.maxOpenConns: 4` /
  `maxIdleConns: 2` (B3 owns the file; the budget conclusion is mine); write the budget down in one
  place; from 500 vehicles on, pgbouncer in transaction mode — which is what makes B-113's higher
  replica counts expressible at all. **(B1's B-005 has the decisive `max_connections = 50` evidence,
  which makes this tighter than the 100 assumed here.)**

## LOW

- **B-115** `deploy/kind/cluster.yaml:33-49` vs `overlays/fabric/ingress-nginx-nodeport.yaml:45` — the
  kind rehearsal runs a single ingress-nginx replica on the control-plane node while FABRIC runs a
  DaemonSet, so the ingress controller's topology is the one published-surface property Stage 2 does
  **not** rehearse — against a plan (§3) whose stated value is "there is very little about this stage
  that won't transfer." Low impact today (the single Ingress object is shape-independent); it matters
  as a gap in the rehearsal's coverage claim, and it is where B-112's placement problem would have
  surfaced for free. Fix: note the exception in the README's environment table, or label both kind
  workers `ingress-ready=true` and install as a DaemonSet there too.

**Verified correct — recorded because the brief asks for an assessment, not because they are findings.**
The device/browser separation is right and well argued: the Ingress routes no device traffic
(`ingress.yaml:26-29`), telemetry reaches Envoy as raw TCP through a NodePort, and
`require_client_certificate: true` sits on the **filter chain** rather than the listener
(`envoy.yaml:75-84`) — the form that fails validation rather than silently serving plaintext. Nothing
in the 30443 path terminates TLS, so no passthrough annotation is needed or possible to get wrong.
Path precedence (`ingress.yaml:31-34`) is correctly described. fleet-api's read-path caps are real and
bounded. The NetworkPolicy set is complete, including the KEDA→`nats:8222` allowance whose absence
would have made the autoscaler silently report zero lag.

## Backpressure chain

**SA** = self-amplifying, **SL** = self-limiting.

**L0 trigger.** TimescaleDB write latency rises. Plausible causes, all present: a rollup pass reading
43–86 M rows; a checkpoint; the 03:17 `pg_dump` on the same spindle; the `FLEET` sort spilling
`work_mem`; or NATS's own file-store IO.

**L1 processor throughput falls 1:1. [SA]** `handle()` holds its pool connection for the whole
transaction and the loop is serial, so per-replica msg/s = 1/(txn latency) exactly. Amplifying because
the rollup competes for the same `db_pool_max: 4`: a slower DB makes each pass longer, holding both a
connection *and* the advisory lock longer, starving the writers further. No threshold — a straight
multiplier.

**L2 JetStream stops delivering. [SL] — the one healthy valve.** `max_ack_pending: 2000` caps the
unacked set; at 20 readings/message that is 40,000 readings ≈ 80 s of a 50-car fleet. Correct
backpressure, correctly chosen.

**L3 redelivery of work still in flight. [SA] — first silent-loss door.** `ack_wait: 30s`: a
transaction slower than 30 s is redelivered while the original replica is still executing it. Two
replicas write the same rows; `readings_pk` absorbs the duplicate so nothing looks wrong — but the
write load has doubled, lengthening the next transaction, blowing `ack_wait` again. **A2's CRITICAL is
sharper and dominates:** on an outage the handler raises and `nak(delay=5)` fires, so five deliveries
at 5 s exhaust the budget in **~25 seconds**, after which JetStream terminates the message. The
`TELEMETRY_DLQ` §6.2:327 specifies **does not exist** — `main.py:141-142`'s "lands in the dead-letter
path" describes a path with no implementation. `BATCHES{outcome="error"}` counts the exception, never
the exhaustion. **A 25-second database hiccup permanently destroys in-flight telemetry, and it
bypasses JetStream replay — the entire stated justification for accepting the single-replica data
tier.** The accepted risk was priced against a buffer that replays; this link means it does not, for
any outage longer than 25 s.

**L4 the stream grows and silently trims. [SL for the broker, data-losing for the pipeline] — second
door.** `max_bytes 4 GiB` + `DiscardPolicy.OLD`. At 50 cars `max_age` trims first and steady state
sits at 3.4/4 GiB (85%); above ~58 vehicles `max_bytes` binds and the replay window collapses as
5.05×10⁶/N seconds. Loss is observable only as `num_pending` **decreasing** while the processor is
down, which no dashboard graphs.

**L4b the buffer degrades the thing it is buffering. [SA] — P-1.** JetStream's FILE store and the
database share one physical filesystem on state-1. Every unacked message is an extra write and extra
retained blocks on the device the DB is already queued behind. No CPU limits on either pod, so they
can also starve each other on 4 cores. Undamped.

**L5 nothing blocks at ingest. [the missing valve].** `publish(..., timeout=5)` succeeds as long as
NATS accepts the write, and with `DiscardPolicy.OLD` a full stream **never refuses one** — so ingest
returns **202** for data JetStream is discarding at the other end. There is a 503 for "buffer
unreachable" and none for "buffer full." **Backpressure stops here and never reaches the device.** One
token at `main.py:65` reconnects the chain to the existing 503 path.

**L5b queueing instead of refusing. [SA].** No `circuit_breakers`, so Envoy's 1024-request defaults
queue into one uvicorn whose publish awaits 5 s, against a p99 < 100 ms SLO. The sim's 10 s client
timeout abandons some sockets and retries, joining the same queue.

**L6 real NATS failure, handled correctly. [SL].** Publish raises → 503 + `Retry-After: 5`.

**L7 device backs off. [SL].** The sim re-queues the chunk and honours `Retry-After`, capped at 30 s
with ±20% jitter. Correct, and the jitter genuinely prevents a 50-sim thundering herd.

**L8 the device stops its own clock. [SL, and it masks everything above].** `flush()` is awaited
inline from the sampling loop and awaits `_back_off` before returning, so while backing off
`car.step()` is never called and **no samples are produced.** A4 measured it: ~80% of readings in an
outage window are never generated. The 20,000-reading buffer documented as "~30 min" can therefore
essentially **never fill** — a 5-minute outage queues ~200 readings where a real device would queue
3,000. It is also an in-memory `deque`, not the on-disk ring §6.5 specifies, so a restart loses it.
**The topology consequence I own: the chain's last link is a valve so effective that it hides every
defect above it. Load tests pass because the load generator reduces its own load whenever the pipeline
is unhappy — which is exactly what real devices do not do.**

**L9 overflow, if ever reached. [data loss, instrumented].** `deque(maxlen=...)` drops oldest, counted
as `sim_readings_dropped_total{reason="buffer_full"}` — **the only loss door in the chain with a metric
on it.**

**L10 recovery. [SA].** A4: the drain is unthrottled — 50 sims × up to 20,000 readings in 500-reading
batches, all at once, into the database that just recovered. L7's jitter covers the *retry* path and
not the *backfill* path, so recovery re-triggers L0 and the chain can re-enter at full amplitude.
`max_ack_pending` bounds it eventually; nothing bounds it at ingest.

**Summary.** Three silent-loss doors (L3, L4, L9 — only the last has a metric). Three self-amplifying
loops (L1, L3, L4b). Two correct valves (L2, L6+L7). One valve that is too effective (L8) and hides
the rest. And one structural gap (L5) that prevents any of this reaching the device as a refusal —
which is why the load test is green and the chain is not.

## Scaling curve

Assumptions: 10 rows/s/vehicle; 2 s batch ⇒ 20 readings/msg, 0.5 msg/s/vehicle; ~70 B/row; ~1.7 KB per
JetStream message; ~5 ms per processor transaction ⇒ ~200 msg/s/replica serially; ~1 ms CPU per ingest
POST; 8 KB index pages. Pricing basis as B1 (EKS us-east-1 on-demand, 730 h, control plane $73/mo,
gp3 $0.08/GB-mo).

| | **50** | **500** | **5,000** | **50,000** |
|---|---|---|---|---|
| rows/s | 500 | 5,000 | 50,000 | 500,000 |
| msgs/s | 25 | 250 | 2,500 | 25,000 |
| raw GB/day | 3.0 | 30 | 302 | 3,020 |
| JetStream rate | 42.5 KB/s | 425 KB/s | 4.25 MB/s | 42.5 MB/s |
| replay window @4GiB | 24 h (age-bound; 3.4/4 GiB) | **2.8 h** | **17 min** | **1.7 min** |
| hot index leaves (10N×8KB) | 4 MB | 40 MB | 400 MB | **4 GB** (+400 MB second index) |
| processor replicas (N/400) | 1 | 2 | **13 (cap 6)** | 125 |
| DB connections at that count | 4 | 8 | 52 | 500 |
| **$/vehicle/mo** | **$13.42** | **$1.84** | **$0.95** | **$0.64** |

**50 — binding constraint: the read path and storage, not throughput.** The write path uses ~10% of
one replica. What binds is the rollup's 43–86 M-row pass every 60 s and 3.0 GB/day into an unenforced
20Gi on a 100 GB filesystem with no compression or retention. **The system is at a wall at the
project's own target.** Minimum topology: the existing 5 nodes — the fix is SQL, not hardware. Breaks
first: state-1's root filesystem fills at ~day 12–14, taking database, buffer and every backup
together (B-101, B-102). Before that, the rollup's cache thrash makes p95 write latency unstable and
the first 25-second stall destroys in-flight telemetry. *Cost: $671.11/mo = $13.42/vehicle (with real
cars instead of in-cluster sims, drop worker-2: $10.94).*

**500 — binding constraint: fixed-interval O(N) rescans.** Both the rollup (60 s) and `FLEET` (2 s/tab)
cross their own intervals between ~50 and ~700 vehicles; `FLEET` goes from ~150–300 ms to ~1.5–3 s, so
polls overlap and the 8-connection pool saturates. The write path still needs only 2 replicas.
Minimum topology: 2 × edge (kills B-107's SPOF) + 2 × pipeline + 1 for NATS off state-1 (B-105) +
1 × r6i.2xlarge DB. **Architectural change: none of it is hardware** — the three §5.2 policies, every
panel and `FLEET` onto the aggregate, chunk interval 1 day → 1 hour, a rollup watermark, lower refresh
intervals, and NATS off the database's disk. **~60 lines of SQL and three YAML values move this wall
10× — the single highest-leverage change in the review.** Breaks first: the rollup stops completing a
pass and trips and sustained alerts silently stop being produced, while `PASSES{outcome="ok"}` still
increments and there is no duration metric on the pass. *Cost: $921.47/mo = $1.84/vehicle.*

**5,000 — binding constraint: the single writer.** 2,500 commits/s and 50,000 rows/s × (1 heap +
2 index inserts + 1 FK probe) on one WAL on one RWO volume, with a serial consume loop capped at 6
replicas ≈ 1,200 msg/s — it cannot keep up at all. Minimum topology: ingest 4 × behind an **NLB**
(L4 — an ALB terminates TLS and destroys the identity model); NATS 3 × clustered R=3; 3 × pipeline
carrying 12–18 processor replicas + pgbouncer; DB on i4i.4xlarge (local NVMe, not a network volume);
**a read replica.** Architectural change: concurrent consume loop; pgbouncer; writes from per-row
`INSERT … ON CONFLICT` to `COPY` into an unlogged staging table + one `INSERT … SELECT`; read traffic
to the replica. **This is the last wall where more nodes help.** Breaks first: lag grows monotonically,
KEDA pins to 6, 24 connections saturate further, the 4 GiB cap is hit in 17 minutes, `discard: old`
begins deleting unacked messages — and ingest keeps returning 202. Silent, unbounded loss.
*Cost: $4,760/mo = $0.95/vehicle.*

**50,000 — binding constraint: the hot index working set and the row-at-a-time write path.** 4.4 GB of
hot B-tree leaves (500,000 distinct `(vehicle_id, metric)` prefixes + 50,000 `(vehicle_id, ts)`) cannot
sit in one machine's shared_buffers alongside 3 TB/day of chunk churn; past ~20–25,000 vehicles every
uniqueness probe becomes a random read and insert throughput falls 10–50×. **`ON CONFLICT` is what
forbids `COPY`, so idempotency itself has to move.** Architectural change: **shard by `vehicle_id`** —
and the existing design hands you the shard key for free, because `TELEMETRY.<vehicle_id>` already
exists (§6.1) and §6.3's documented upgrade path for per-vehicle ordering is the *same* change as
partitioning for write capacity, which is a genuinely good property of the original design. Either
Citus / N independent Timescale shards with routing in the processor, or move the raw tier to a
columnar store and keep Postgres for `vehicles`/`trips`/`alerts` only. Drop `readings_pk` as the
idempotency mechanism and dedupe in the 1-minute aggregate. Also raise `SIM_BATCH_SECONDS` to 10: it
cuts commits/s 5× for 8 s of latency and is the cheapest single lever at this scale.
*Cost: ~$31,991/mo = $0.64/vehicle.*

**Shape.** $13.42 → $1.84 → $0.95 → $0.64. The steep part is amortising fixed cost; the flat part is
the real unit economics. Between 5,000 and 50,000 you save only 33% per vehicle for 10× the fleet,
because by then you pay marginal storage, WAL and network rather than spreading a control plane.
Marginal cost is ~$0.60/vehicle/mo, and **the largest single lever on it is retention**: raw at 70 B/row
with 7-day retention is ~$0.42/vehicle/mo of hot storage; compressed 15× with raw dropped at 24 h it is
~$0.04. **The policies absent from `db/migrations/` are not a performance detail — at the top of the
curve they are most of the bill.**

**Walls more nodes cannot fix.**
1. **The 500-vehicle rollup wall.** `pg_try_advisory_lock` elects exactly one replica, so N nodes give
   you one rollup worker — and more nodes make it strictly **worse** (more writers contending with the
   single pass). Only the SQL fixes this.
2. **The 5,000-vehicle commits/s wall.** One WAL, one writer, one RWO volume. Six replicas queue harder
   on the same `fsync`; KEDA past saturation *lowers* throughput by adding connections.
3. **The ~20–25,000-vehicle index working set.** A RAM property of 10N distinct prefixes versus one
   machine. **Invariant to `chunk_time_interval`** — smaller chunks mean the same 10N hot leaves in
   more, smaller indexes, so the fix for the rollup's scan is *not* a fix for this. A bigger instance
   buys a linear factor and then stops. Only sharding divides it.
4. **state-1's 100 GB.** local-path + RWO welds the pod to the node. Adding worker-3 adds zero bytes to
   the only volume the database can use. Failover is not slow, it is **absent**: the PV's nodeAffinity
   means a rescheduled `timescaledb-0` stays Pending until state-1 returns — correct behaviour, but it
   means MTTR equals node-repair time, and the backup meant to shorten it is on the same disk (B-101).
5. **The edge-1 device path.** The HPA adds replicas to a 2-vCPU node, and one address in the server
   certificate's SANs means you cannot redirect the fleet to another node's NodePort without reissuing
   the cert and restarting every device (B-107).

## Verdicts

- **P-1 CONFIRMED** — all four workloads carry `tier: state`; the feedback loop is real and undamped;
  fix costs $0 on FABRIC. Filed as **B-105**. **Two findings beyond the claim:** the 20Gi *backup* PVC
  also binds on state-1, voiding the documented recovery path (**B-101**, CRITICAL), and local-path
  enforces no capacity at all, so the blast radius is the node's filesystem rather than a PVC
  (**B-102**).
- **P-3 CONFIRMED** (signal/topology half; B1 owns the arithmetic). Two additional defects: the
  intermediate replica counts are unreachable in steady state, and `minReplicaCount: 1` guarantees zero
  headroom. On a constant-rate workload an autoscaler cannot contribute to steady-state capacity at
  all; KEDA's one genuine earner is backlog drain. Filed as **B-109**.
- **P-4 CONFIRMED, and worse than claimed** — wrong signal, *plus* the entire dynamic range is spent
  between N≈140 and N≈280 at 7% of the node. Filed as **B-108**; the real answer is a bounded queue
  (**B-110**), not a different autoscaler.
- **P-5 CONFIRMED, and A2's numbers are materially worse than the claim** — 43–86 M rows/pass, not
  ~10.8 M, because no index supports a metric-leading predicate and 1-day chunks make the 6-hour window
  span whole chunks. **The cap is at or below the project's own 50-car target**, and the mechanism is
  not just elapsed time but complete eviction of the hot index leaves the writers need — a cache-thrash
  loop on a 60-second clock feeding directly into P-1's IO contention. Also the clearest wall in the
  review that **more nodes make worse, not better.** Curve consequence filed as **B-104**.

## Coverage

Read in full: the inventory and technical plan; all 12 `deploy/k8s/base/*.yaml`; all four
`overlays/fabric/*`; `overlays/kind/kustomization.yaml`; `deploy/kind/cluster.yaml`;
`deploy/envoy/envoy.yaml`; the Grafana datasource and dashboard (queries + refresh);
`001_init.sql`/`003`; `ingest-api/app/{main,settings}.py`; `stream-processor/app/{main,rollup,settings}.py`;
`fleet-api/app/{queries,settings}.py`; `vehicle-sim/app/{main,settings}.py`; `web-ui/nginx.conf`;
`fleetctl.py` (config/node shapes, RKE2 server config, tunnel command).

Could not assess: **B-106's live reachability** — the DaemonSet + NodePort + routed FABNetv4 are all
three in the repo, but whether one slice node's address is reachable from another is a testbed-routing
property I cannot verify without a FABRIC call; treat the reachability step as needing live
confirmation before publication. **Every runtime number in the curve** is modelled from the repo plus
the plan's own measurements (§14's 1,750 readings/min, §15's lag≈40 at 50 cars, the ~600k/60 s drain);
no load test was run. The assumptions most worth measuring first, in order: processor transaction
latency (~5 ms — sets every replica count), ingest CPU per POST (~1 ms — sets all of B-108),
per-message JetStream bytes (~1.7 KB — sets every replay window), and effective `shared_buffers`
(~2.5 GB assumed — **B1 subsequently established that `timescaledb-tune` reads the cgroup limit and
writes `shared_buffers = 1GB` at the 4Gi limit, so my 2.5 GB assumption is too generous and the
cache-thrash conclusion in B-104 is correspondingly *stronger* than stated**). Secrets never opened.
`kubeconform`/`kubeval`/`kustomize`/`trivy`/`shellcheck`/`ruff`/`mypy`/`pip-audit` absent, so manifest
validation was render-correctness only.
