# findings-B1 — k8s resource sizing, reliability config, cost model

Reviewer B1. Owns requests/limits/QoS, probes, graceful shutdown, rollout strategy, PDBs, replica
counts, scheduling — plus the dollar model. Baseline reproduced: 48/47 resources render.

**One declared Docker action:** four `docker run --rm` containers against the **already-present**
`timescale/timescaledb:2.17.2-pg16` image (verified local via `docker image inspect` first — no
pull), entrypoints overridden so Postgres never started, no volumes/ports/network. This produced the
`max_connections = 50` evidence that decides P-3. Changed no local Docker state.

## HIGH

### B-001 — the exec `pg_isready` livenessProbe will kill TimescaleDB during crash recovery
`deploy/k8s/base/timescaledb.yaml:87-92`

`initialDelaySeconds: 30` + default `failureThreshold: 3` × `periodSeconds: 15` = **the container is
killed 75 s after start** if `pg_isready` has not succeeded. `pg_isready` returns exit 1 (*rejecting
connections*) for the entire duration of WAL replay, so any recovery longer than 75 s is killed and
restarted from the last checkpoint — **a permanent crash loop on exactly the event that causes it**
(unclean node reset, OOM kill per B-002, FABRIC VM reboot). The same window covers *first boot*:
this image runs `initdb` + `000_install_timescaledb.sh` + `001_timescaledb_tune.sh` before accepting
connections, on a cold `local-path` volume on a FABRIC VM. Per A2, a ~25 s DB outage permanently
destroys in-flight telemetry, so every probe-induced restart is a data-loss event. Stage 3 has never
run (§15), so this has never been exercised on slow disk.

**Asked directly whether this probe should exist at all: no — delete it.** A liveness probe is only
correct when a restart is cheaper than the wedge it clears; for a 20 Gi SPOF Postgres a restart is
never cheap, and there is no wedge a restart fixes that readiness + alerting does not handle better
(readiness already pulls the pod from the headless Service's endpoints; the processor naks and
JetStream retains).

**Fix:** delete `livenessProbe` (:87-92); add `startupProbe` with the same exec, `periodSeconds: 5`,
`failureThreshold: 60` (5 min budget, and it suppresses liveness if anyone re-adds it); keep
readiness as-is. If liveness must stay for policy reasons it must be gated behind the startupProbe
with `failureThreshold: 10`.
**Depends on B3's B-207** — see Reliability tradeoffs §1.

**Verify:** force a recovery start (`pg_ctl -m immediate stop` inside the pod) and confirm the
container is not restarted while recovery runs; `restartCount` stays 0.

### B-002 — the 1Gi request / 4Gi limit makes the DB the most evictable pod on state-1, and the image tunes to the *limit*
`deploy/k8s/base/timescaledb.yaml:93-98`

The image's `/docker-entrypoint-initdb.d/001_timescaledb_tune.sh` reads the **cgroup** limit
(`/sys/fs/cgroup/memory.max`) and passes it to `timescaledb-tune`. **Verified by dry-run against the
pinned image at 4 GB:** `shared_buffers = 1GB`, `effective_cache_size = 3GB`,
`maintenance_work_mem = 512MB`, `work_mem = 5242kB`, `autovacuum_max_workers = 10`,
`max_worker_processes = 23`. **`shared_buffers` alone equals the entire 1Gi request.**

The pod therefore runs permanently at 2–4× its request in Burstable QoS — precisely the kubelet's
eviction ranking key: among Burstable pods, the largest usage-above-request is evicted first. On
state-1 that is the database by a wide margin (nats requests 256Mi and uses ~400Mi; the DB requests
1Gi and uses 2–3Gi). It is also the first candidate for a cgroup OOM kill when 50 backends + 10
autovacuum workers + `maintenance_work_mem` coincide — which lands on B-001. Note state-1 is **not**
overcommitted at the node level (requests ≈1.5Gi, limits ≈5.9Gi of 10 GB), so this is a QoS/cgroup
defect, not node capacity. `effective_cache_size = 3GB` additionally lies to the planner about cache
it must share with `shared_buffers` inside the same 4Gi cgroup.

**Fix:** `requests: {cpu: 1, memory: 4Gi}` and `limits: {memory: 4Gi}` — request == limit on memory
makes it **Guaranteed**, un-evictable ahead of every other pod, and honest about what the image
already configures. Then pin the tuning in the manifest rather than deriving it from whichever
machine ran `initdb` first: add `TS_TUNE_MEMORY=4GB`, `TS_TUNE_NUM_CPUS=2`, `TS_TUNE_MAX_CONNS=200`
to the container env (see B-013).

**Verify:** `qosClass` returns `Guaranteed`; `SHOW shared_buffers; SHOW max_connections;` matches the
declared env on a freshly initialised volume.

### B-003 — the ingest PDB makes `kubectl drain edge-1` hang forever, and protects nothing in the drain the plan tests
`deploy/k8s/base/ingest.yaml:217-228` with `deploy/k8s/overlays/fabric/placement.yaml:12-21`

`minAvailable: 1` over 2 replicas allows exactly one disruption. The overlay pins ingest to
`tier: edge`, and **edge-1 is the only node with that label**. Drain edge-1: the first eviction
succeeds, the evicted pod has nowhere to go and stays Pending, `allowedDisruptions` drops to 0, and
the second eviction is rejected with 429 for as long as the drain retries. Meanwhile the §P7 exit
test (`drain worker-1`) never touches ingest at all, so §10's stated rationale — "so a `kubectl
drain` during the Stage 3 exit test doesn't black out ingestion" — is not what this PDB does. The 2
replicas and the HPA's 2→4 range are also fault-tolerance theatre: all 4 land on one 2 vCPU / 4 GB
VM, so a single node loss takes 100% of ingestion regardless of replica count.

**Fix:** label worker-1/worker-2 `tier=edge` in addition to `tier=pipeline`
(`deploy/fabric/fleetctl.py:604` already writes a single `node-label` and accepts a list) and change
the overlay's ingest `nodeSelector` to a `nodeAffinity` **preference** for `tier=edge` — the NodePort
is reachable on every node, so only the *published address* needs to be edge-1, not the pods. If the
hard pin must stay, change the PDB to `maxUnavailable: 1` and document edge-1 as non-drainable.
**⚠ Contested — see Reliability tradeoffs §3. B2 filed the certificate-SAN half as B-107.**

**Verify:** on a scratch kind cluster, pin a Deployment to one node and confirm the drain blocks.

### B-004 — the documented PDB verification step can permanently wedge the data tier on kind
`deploy/k8s/README.md:180-181`

`kubectl drain fleet-worker --ignore-daemonsets --delete-emptydir-data` is presented as a safe check
("PDB: drain a node, ingest stays up"). kind's `standard` StorageClass is rancher
`local-path-provisioner`, which creates PVs with a **required node affinity**. Neither StatefulSet
has a PDB, so if `timescaledb-0` or `nats-0` is on `fleet-worker`, the drain evicts it and the
replacement can never be scheduled — its PV is pinned to the node now cordoned. **The command exits
successfully and the database is gone** until someone runs `uncordon`. `deploy/kind/cluster.yaml:32-51`
declares one control-plane and two workers, and kind retains the control-plane `NoSchedule` taint
whenever workers are present, so there are two schedulable nodes and the odds are 50% per run.

**Fix:** in the README, name the node explicitly and pre-check it — `kubectl -n fleet get pod -o
wide | grep -E 'timescaledb|nats'`, drain the node that does **not** hold them — and add the sentence
that local-path PVs are node-affine so draining the data node is a restore exercise, not a drain
test. **Deliberately do NOT add a PDB to either StatefulSet**: `minAvailable: 1` on a 1-replica
workload converts this silent failure into a drain that blocks forever, which is worse.

**Verify:** `kubectl get pv -o jsonpath='{.items[*].spec.nodeAffinity}'` shows the required hostname
term for both PVCs.

### B-005 — KEDA's 6-replica ceiling aims 24 connections at a database whose effective `max_connections` is **50**, not 100
`deploy/k8s/base/processor.yaml:94-95` + `services/stream-processor/app/settings.py:27`

The ceiling is not the Postgres default: `timescaledb-tune` writes `max_connections = 50` at
`initdb`, derived from the 4Gi limit (verified by dry-run). `TS_TUNE_MAX_CONNS` is not set anywhere.

| Client | Connections |
|---|---|
| processor at KEDA max (6 × `db_pool_max: 4`) | **24** |
| fleet-api (2 × 4) | **8** |
| Grafana per viewer (8 panels @ `refresh: 5s`, **no `maxOpenConns`** in the datasource) | **8**, uncapped per tab |
| postgres-exporter | 1–2 |
| pg-backup (nightly) / migrate (per apply) | 1 each |

**42 of 50 (84%) at steady state with a single Grafana viewer**; the nightly dump plus a
`k8s-apply` takes it to 44; a second browser tab — and `grafana.yaml:64-65` enables embedding
specifically so the web UI iframes it, so every open tab is a viewer — **exhausts it.** There is no
reserve: `superuser_reserved_connections` defaults to 3, but `POSTGRES_USER=fleet` is the bootstrap
superuser, so every client can consume the reserved slots too — meaning during a connection storm
`./fc.sh k8s-psql` cannot get in to diagnose it either.

On exhaustion Postgres returns `FATAL: sorry, too many clients already`, the pool checkout fails,
`handle()` raises, the message is naked, lag climbs, and **KEDA responds to a DB-saturation event by
adding DB writers.** The repo supplies its own proof that DB unavailability drives the autoscaler:
the *documented* way to demonstrate 1→6 (`deploy/k8s/README.md:161-168`) is to sever the processor's
path to the database. Combined with A2's ~25 s redelivery budget and no DLQ, the loop **loses
telemetry** rather than merely slowing down.

**Fix, in cost order:** (1) `PROCESSOR_DB_POOL_MAX=2` in `processor.yaml` → 6 × 2 = 12, total 30/50;
the processor is I/O-bound on one `executemany` per message and the repo's own evidence is that *one*
replica holds lag at ~40 at 50 cars. **(1) alone resolves P-3 and preserves the "KEDA 1→6" claim.**
(2) `maxReplicaCount: 4` — a fallback, see Reliability tradeoffs §4. (3) declare the ceiling:
`TS_TUNE_MAX_CONNS=200` with B-002's request. (4) structural: pgbouncer in **transaction** pooling
mode — a drop-in here precisely because §5.3 chose `SET LOCAL` for the RLS context, which is
transaction-scoped. (5) `advanced.horizontalPodAutoscalerConfig.behavior.scaleUp` with a
`+2 pods / 60s` policy so DB slowness cannot drive 1→6 in a single step.

**Verify:** `SHOW max_connections; SELECT count(*), application_name FROM pg_stat_activity GROUP BY
2 ORDER BY 1 DESC;` during the README's own 1→6 backlog drain.

## MEDIUM

### B-006 — the processor has no readinessProbe, so a rolling update reports success while nothing consumes
`deploy/k8s/base/processor.yaml:64-68`

With `replicas: 1` and no `strategy`, defaults are `maxUnavailable: floor(0.25) = 0` and
`maxSurge: ceil(0.25) = 1`: the new pod is created first, then the old is deleted **as soon as the
new one is Available**. A container with no readinessProbe is Ready the moment it starts — but
`main.py:162` starts the metrics server and only `main.py:174` does `pool.open(wait=True,
timeout=60)` followed by `pull_subscribe` at `main.py:108`. So the Deployment declares the new
replica Available **up to 60 s before it can consume a single message**, and terminates the only
working replica. Lag grows with no error and `kubectl rollout status` says `successfully rolled out`.
The tcpSocket liveness probe does not help — it probes the same port that is open before the pool
exists.
**Fix:** add `minReadySeconds: 20` (one line, manifest-only, closes most of the window); properly,
move `start_http_server` to after `pool.open()`, add `readinessProbe: {tcpSocket: {port: metrics},
periodSeconds: 5}` and a `startupProbe` with `failureThreshold: 15` so the 15 s-initialDelay liveness
probe cannot fire during the 60 s pool-open window.
**Verify:** `rollout restart deploy/processor` while watching `processor_consumer_pending` — no step
increase that outlives the rollout.

### B-007 — no `terminationGracePeriodSeconds`, and the unprocessed remainder of a fetch is never naked
`deploy/k8s/base/processor.yaml:26-74` + `services/stream-processor/app/main.py:122-149`

The SIGTERM path itself is sound: the handler is registered, the `while not _shutdown.is_set()` loop
exits within `fetch_timeout_seconds` (1.0 s), each message is acked only after its rows commit, and
`sh -c "exec …"`/`python -m` make the app PID 1 so the signal arrives. The grace period is the
default 30 s and the in-flight batch finishes well inside it. **The defect is the remainder:** the
`for msg in msgs` loop at :134 does not check `_shutdown`, and nothing `nak`s the messages still
unprocessed when the loop ends — `nc.drain()` at :149 closes the connection and leaves them to time
out after the full `ack_wait: 30 s` before redelivery. Scaling 6→1 after a drain strands up to
5 × 100 = 500 messages for 30 s each.
**Fix:** `if _shutdown.is_set(): await msg.nak(); continue` for the remainder; set
`terminationGracePeriodSeconds: 45` explicitly (> `ack_wait`) so the value is a decision rather than
a default — the rollup's TRIPS query can hold `asyncio.gather` past 30 s at 50 cars, with no
`statement_timeout` configured anywhere to bound it.
**Verify:** scale 6→1 during a backlog and confirm `nats consumer info` shows no 30 s plateau in
`num_ack_pending`.

### B-008 — no `preStop` hook anywhere, so every rollout races endpoint removal and Envoy hard-kills in-flight mTLS
`deploy/k8s/base/ingest.yaml:89-128`, `fleet-api.yaml:53-114`

kubelet sends SIGTERM at the same moment the Endpoints deletion begins propagating; with no `preStop`
delay the pod stops accepting while traffic is still being sent to it. For ingest it is worse than a
race: Envoy terminates on SIGTERM **without draining listeners**, so every in-flight TLS session on
8443 is reset mid-batch. The admin interface that would drain it gracefully already exists and is
already noted in this file's own comment ("it carries /quitquitquit"), bound to `127.0.0.1:9901`. For
fleet-api the consequence is a visible 502 through ingress-nginx on every `k8s-apply` — during a
demo. The sims' store-and-forward absorbs the ingest case, which is why this is MEDIUM.
**Fix:** on the envoy container, `lifecycle.preStop.exec.command: ["sh","-c","curl -XPOST
http://127.0.0.1:9901/drain_listeners?graceful && sleep 5"]` (the image is Ubuntu-based and ships
curl); on ingest-api, fleet-api and web-ui, `["sleep","5"]`. uvicorn's own SIGTERM handling then
drains in-flight requests inside the 30 s grace.
**Verify:** `rollout restart deploy/fleet-api` while polling `/api/v1/summary` — no non-200.

### B-009 — all ten workloads are Burstable with flat priority, so after a drain the load generators outrank nothing
`deploy/k8s/base/kustomization.yaml:16-33` with `vehicle-sim.yaml:100-107`

**Confirmed exhaustively against the rendered overlay:** every container in all 48 resources sets both
`cpu` and `memory` requests and a `memory` limit; none sets a `cpu` limit (deliberate and documented
at `nats.yaml:102-105`); so there are **zero BestEffort and zero Guaranteed pods — all ten workloads
are Burstable.** The task's premise that fleet-api, web-ui, grafana, nats, vehicle-sim, migrate-job
and pg-backup have no requests is **refuted** — they all do.

The real defect is flat priority: drain worker-1 and all 50 sims (`tier: pipeline`) pile onto
worker-2 alongside the processor, fleet-api, web-ui and Grafana — ~4.8 GiB of requests and ~9.7 GiB
of *limits* on an 8 GB node. Requests still fit, so scheduling succeeds and the problem is invisible
until memory pressure, at which point eviction order is decided by usage-above-request and pod
priority — and a *vehicle simulator* outranks nothing.
**Fix:** three PriorityClasses — `fc-data` (1000: nats, timescaledb), `fc-serving` (500: ingest,
fleet-api, processor, web-ui), `fc-load` (**−10**: sim-car, grafana) — and `priorityClassName` on each
pod spec. Negative priority on the sims makes them the explicit first thing preempted, which is the
correct answer for a load generator. **See Reliability tradeoffs §5 for the demo caveat.**
**Verify:** `grep -c priorityClassName` on the render equals 10.

### B-010 — `replicas: 2` with no spread constraint, so the HA claim is unenforced
`deploy/k8s/base/fleet-api.yaml:36-38`, `web-ui.yaml:36`

Both files justify the second replica explicitly ("the Stage 3 exit test drains worker-1, and a
one-replica API would take the UI down with it"), but nothing makes the replicas land on different
nodes. The scheduler's cluster-level default spreading uses `maxSkew: 3`, which with 2 replicas
constrains nothing; `PodTopologySpread` scoring makes co-location unlikely on an idle cluster but
never prevents it, and **after a drain-and-uncordon both replicas deterministically end up on
whichever node stayed up.** On FABRIC the pipeline tier is exactly two nodes, so a co-located pair
plus a worker loss is a full outage of the thing the replica count exists to protect.
**Fix:** `topologySpreadConstraints: [{maxSkew: 1, topologyKey: kubernetes.io/hostname,
whenUnsatisfiable: ScheduleAnyway, labelSelector: …}]` on both. **`ScheduleAnyway`, not
`DoNotSchedule`** — with 2 pipeline nodes and `maxSurge: 1`, a rollout creates a third pod and
`DoNotSchedule` at `maxSkew: 1` would make it unschedulable and stall the rollout. Do **not** add it
to ingest; its tier is one node (B-003), so it would be inert.
**Verify:** both replicas on distinct nodes after a `rollout restart`.

### B-011 — the sims have no probes and no volume, so a wedged sim is invisible and an eviction discards the buffer
`deploy/k8s/base/vehicle-sim.yaml:63-107`

No readiness, liveness or startup probe on the only workload with none — yet it serves Prometheus
metrics on 9101, so a probe target already exists. A sim whose httpx client has deadlocked, or whose
certificate reload failed, stays `Running` and `1/1` forever while producing nothing; the only signal
is a Grafana panel going flat. Separately the store-and-forward ring is an **in-memory `deque`**, not
the bounded on-disk ring §6.5 specifies, and the pod's only volume is the read-only cert CSI mount —
so eviction or reschedule drops it, and `main.py:179-186` exits the loop on SIGTERM and closes the
client in `finally` with **no final flush**. The Stage 3 exit criterion is "surviving a node drain of
worker-1 … without data loss", the sims are pinned to `tier: pipeline`, and that drain is therefore
guaranteed to drop whatever each evicted sim had buffered. In steady state the buffer holds one batch
(~20 readings) so realistic loss is small; during the NATS-outage chaos case it holds everything.
**Fix:** `readinessProbe: {tcpSocket: {port: metrics}, initialDelaySeconds: 5, periodSeconds: 10}`
plus a matching liveness with `failureThreshold: 3` (a sim restart is genuinely cheap — the opposite
of B-001); an `emptyDir` at `/var/lib/sim` plus `SIM_BUFFER_PATH` so the ring survives a container
restart; and a final `await forwarder.flush(...)` after the loop (A4 owns the app half).
**Verify:** delete a sim pod during an injected NATS outage and confirm
`sim_readings_dropped_total` does not step.

### B-012 — `concurrencyPolicy: Forbid` with no deadline means one hung `pg_dump` silently stops every future backup
`deploy/k8s/base/pg-backup.yaml:28-31`

`pg_dump` takes an `ACCESS SHARE` lock and can block indefinitely behind a conflicting lock — and
TimescaleDB's own compression and retention policies take exclusive locks on chunks on a schedule. A
job that never exits is never "completed", so `Forbid` **suppresses all subsequent runs**,
`failedJobsHistoryLimit` never increments, and nothing fails loudly. There is also no
`startingDeadlineSeconds`, so a cluster down across several windows accumulates missed schedules.

**This escalates the plan's own ACCEPTED-RISK.** §10 and §12 accept the single-node data tier
explicitly, and the documented remediation is this CronJob plus a rehearsed restore in P8. **A
remediation that can stop running without producing an error is not sufficient to carry an accepted
risk of that size** — the first anyone would learn of it is during the restore drill, or the real
restore.
**Fix:** `activeDeadlineSeconds: 3600` on the jobTemplate, `startingDeadlineSeconds: 3600` on the
CronJob, `-c statement_timeout=1800000` on the `pg_dump` connection (:67); then alert on
`kube_cronjob_status_last_successful_time` older than 36 h. Also note the PVC is 20Gi holding 7 daily
`-Fc` dumps of a database §6.4 sizes at ~4 GB/day raw — compressed custom-format dumps will fit, but
the `find -mtime +7 -delete` at :73 runs *after* the dump, so the volume must hold 8 at peak.
**(B2 filed the same-node placement as B-101 CRITICAL; B3 filed encryption/verification as B-223.)**
**Verify:** `kubectl create job --from=cronjob/pg-backup backup-test` on kind and confirm it is
killed at the deadline rather than hanging.

## LOW

- **B-013** `timescaledb.yaml:60, 93-98` — the database's entire configuration is a function of
  whichever machine first ran `initdb`, and is nowhere in the repository.
  `001_timescaledb_tune.sh` runs **only** from `/docker-entrypoint-initdb.d/`, once, on an empty
  `PGDATA`. It derives memory from the cgroup limit (so 4Gi in both environments) but CPU from the
  container's *visible CPU set* — and because the manifest sets no CPU limit, that is the **node's**
  core count: 4 on state-1, but whatever Docker Desktop allocates on the kind laptop (12 here). So
  `max_worker_processes`, `max_parallel_workers` and `autovacuum_max_workers` differ between kind and
  FABRIC, and `max_connections` would silently change if anyone edited the memory limit — without
  rewriting `postgresql.conf`, because `initdb` has already run. **This is the one place where §4
  rule 2's "no environment branching" is violated implicitly rather than in code.** Fix: add
  `TS_TUNE_MEMORY=4GB`, `TS_TUNE_NUM_CPUS=2`, `TS_TUNE_MAX_CONNS=200` to the container env — exactly
  the argument `kustomization.yaml:42-54` makes for the shared ConfigMaps.
- **B-014** `ingest.yaml:208-214` — the HPA's `Resource` metric sums usage and requests across all
  containers declaring a request: envoy 50m + ingest-api 50m = 100m, so the scale-up threshold is
  **70m of combined CPU**. Envoy does the mTLS handshakes and will dominate it, so this is really an
  Envoy-handshake autoscaler that happens to add API replicas too. Defensible — handshake load *is*
  the ingest bottleneck — but it is not what the comment at :176-178 claims the request is for, and it
  cannot distinguish a connection storm from a batch-size change. Fix: switch to a
  `ContainerResource` metric naming `container: envoy` (GA since 1.30; the cluster is 1.37), or keep
  the aggregate and amend the comment.
- **B-015** `deploy/k8s/README.md:140` — the "~600k backlogged messages drained in ~60s" figure is not
  dimensionally reconcilable. At `SIM_SAMPLE_HZ=1` / `SIM_BATCH_SECONDS=2` each message carries 20
  readings, so 50 cars produce **25 messages/s** — accumulating 600,000 messages takes ~6.7 hours,
  while the documented procedure builds the backlog by deleting a NetworkPolicy and waiting for lag to
  pass 500 (~20 seconds of accumulation). Draining 600k in 60 s would also mean 10,000 msg/s × 20
  readings = 200,000 rows/s into a Postgres with a 500m CPU request. Either the figure counts readings
  rather than messages, or the run was longer than described. **Matters because this is the only
  measurement cited for the 6-replica ceiling being survivable**, and B-005 turns on how much write
  concurrency the DB actually absorbed. Fix: restate with the unit and the accumulation window, and
  record `processor_rows_written_total` delta and `pg_stat_activity` peak alongside it.
- **B-016** `grafana.yaml:31, 104-119` — `replicas: 1` with an `emptyDir` state volume and no PDB is
  **the right call**, and correct by omission in three ways worth recording so nobody "fixes" them: no
  PDB on a 1-replica workload (a `minAvailable: 1` PDB there blocks `kubectl drain` forever — the
  absence is the feature), `emptyDir` rather than a PVC because everything is provisioned from
  ConfigMaps, and a single replica because two Grafanas with independent SQLite stores is a known-bad
  configuration. The only gap is that the resulting ~15 s dashboard outage during `drain worker-1` is
  undocumented. Fix: one line in the README's "Things that will bite you".

## Cost model

**All of this is hypothetical.** The real deployment runs on **FABRIC**, an NSF-funded research
testbed, where the five VMs, their disks and all network transfer are **free** — the only cost is
slice-lease time. These numbers answer "what would this shape cost in production"; nothing in the
repository pays them.

**Assumptions** (per `review/00-inventory.md` §8, verbatim): AWS EKS `us-east-1`, Linux, on-demand,
Nov 2025 public list. Control plane $0.10/cluster-hour. **730 hours/month.** Node baseline = the
FABRIC shape. Load model 10 rows/s/vehicle, 2 s batch, curve 50/500/5,000/50,000 (the curve is B2's;
I size for the 50-car P8 target). Storage per §6.4: ~70 B/row, ~3–4 GB/day at 50 cars. Rates: gp3
$0.08/GB-mo (3,000 IOPS and 125 MB/s included), NLB $0.0225/LB-hr + $0.006/NLCU-hr, NAT $0.045/hr +
$0.045/GB, cross-AZ $0.01/GB each way, internet egress first 100 GB free.

**Excluded explicitly:** CloudWatch, S3 (the CronJob writes to a PVC), EBS snapshots, Route 53, KMS,
Secrets Manager (sealed-secrets is in-cluster), ECR (images on GHCR; inbound to AWS is free), support,
taxes, RI/Savings Plans/Spot (§8 says on-demand), and Keycloak (not built — P3). Internet egress is
$0 because browser traffic is a few GB against the free tier.

### 1. Node mapping

| FABRIC VM | Shape | EC2 | $/hr | $/month |
|---|---|---|---|---|
| cp-1 | 4 vCPU / 8 GB | `c5.xlarge` | 0.17 | 124.10 |
| edge-1 | 2 / 4 | `c5.large` | 0.085 | 62.05 |
| worker-1 | 4 / 8 | `c5.xlarge` | 0.17 | 124.10 |
| worker-2 | 4 / 8 | `c5.xlarge` | 0.17 | 124.10 |
| state-1 | 4 / 10 | `m5.xlarge` (4/16) | 0.192 | 140.16 |

`c5` is an exact match on both axes for the 1:2 nodes. No family offers 10 GB, so state-1 rounds up to
`m5.xlarge` — which is also what `deploy/fabric/README.md:122` says it wants. **Compute subtotal
$574.51.**

### 2. Current config

| Line | Arithmetic | $/mo |
|---|---|---|
| Compute, 5 nodes | above | 574.51 |
| EKS control plane | 0.10 × 730 | 73.00 |
| EBS gp3 root | 250 GB × 0.08 | 20.00 |
| EBS gp3 PVCs | 45 GiB × 0.08 | 3.60 |
| Load balancer | NodePort only | 0.00 |
| Data transfer | single AZ | 0.00 |
| **Like-for-like** | | **$671.11** |

The $73 control plane is deliberately added *on top of* cp-1 rather than replacing it: that
double-count is what a naive lift-and-shift actually costs, and removing it is an optimization, not
an accounting correction.

Production adders: NLB for ingest $20.81, NLB for ingress-nginx $17.03, NAT gateway $33.30, cross-AZ
if spread for HA $7.88 ⇒ **production-realistic $750.13**. Note the ingest LB **must** be an NLB in
TCP mode, never an ALB: §10 forbids anything terminating TLS in front of 30443, or the client
certificate never reaches Envoy and the whole identity model collapses. That constraint is a cost
constraint too — ALB would have been cheaper per-LCU.

### 3. What the workload actually needs

Summing rendered requests at the full P8 target (50 sims, KEDA 6, HPA 2): **CPU 2,830m**, **memory
6,464 Mi (6.31 GiB)**; platform add-ons (cert-manager ×3, csi DaemonSet, KEDA ×3, ingress-nginx,
sealed-secrets, CoreDNS, metrics-server, CNI) ≈ **1.5 vCPU / 2.5 GiB**. Total ≈ **4.3 vCPU /
8.8 GiB against 18 vCPU / 38 GB — 24% CPU and 23% memory committed.** Memory *limits* sum to
15.5 GiB, still 41% of capacity. In production the 50 sims are vehicles in the world, not pods, which
removes another 1.25 vCPU / 3.2 GiB and leaves ~3.1 vCPU / 5.6 GiB. **The FABRIC shape is roughly
3–4× larger than the workload it runs** — which is where the savings are.

### 4. Optimized

| Change | Rationale | Δ $/mo |
|---|---|---|
| Delete cp-1 | EKS's managed control plane is what the $73 buys; keeping a 4-vCPU node to run what the RKE2 server ran is paying twice. Its tenants total <300m/500Mi and fit on a worker. | −124.10 |
| Delete the single-node edge tier | edge-1 exists only because FABRIC has no load balancer. The NLB production needs anyway fronts ingest wherever it runs — **and this is the fix for B-003, so it improves reliability.** | −62.05 |
| 2 × `m6g.large` (2/8, $0.077) stateless | 2.7 vCPU / 4.9 GiB of production demand against 4/16, with headroom to lose one node. | −135.78 |
| 1 × `m6g.xlarge` (4/16, $0.154) state | Holds B-002's Guaranteed 1 vCPU/4 GiB DB plus nats, exporter and the nightly dump, with the 16 GB the README asks for. | −27.74 |
| Root volumes 20 GB × 3 | 60 GB + 45 GiB PVCs = 105 GB. **PVC sizes unchanged** — §6.4 and §12 both show 20Gi is already only ~5 days. | −15.20 |
| 2 × NLB | Required by the edge-tier removal. | +37.84 |

**Optimized total: $344.08/mo** (2 × m6g.large 112.42 + m6g.xlarge 112.42 + control plane 73.00 +
EBS 8.40 + NLB 37.84). **$671.11 → $344.08 = −$327.03/month (−48.7%)** against like-for-like, or
**−$406.05 (−54.1%)** against the production-realistic $750.13 (NAT goes away with public subnets +
VPC endpoints; cross-AZ goes away by staying single-AZ, which is what FABRIC does anyway).

**x86 fallback.** Graviton needs arm64 images; all the base images publish arm64, but CI builds a
single architecture today, so this is a real prerequisite, not a free win. Without it: 2 × `m5.large`
+ 1 × `m5.xlarge` ⇒ **$399.56/month (−40.5%)**. I would not use `t3.large` despite being $18 cheaper
— burst credits under a sustained 500 rows/s ingest is a reliability trade for a rounding error.

**Two cuts I explicitly did not make:** the 45 GiB of PVCs (§12 already flags 20Gi as a ~5-day
runway), and gp3 → anything smaller. At 500 rows/s the DB writes ~35 KB/s logically and maybe
1–2 MB/s of WAL, so gp3's included 3,000 IOPS / 125 MB/s is ample; `io2` would be waste and `gp2` the
same price with worse baseline IOPS.

## Reliability tradeoffs

1. **Deleting the TimescaleDB livenessProbe (B-001) removes an automatic recovery path.** If Postgres
   wedges in a way a restart would clear, nothing will restart it. I still recommend it: for a
   single-replica database with A2's ~25 s data-loss budget and no DLQ, "a human decides to restart"
   beats "kubelet guesses", and the failure is loud (readiness fails → fleet-api 503s on `/readyz`,
   the processor naks, lag climbs). **The condition for accepting this is that the §9 lag alert
   actually exists and pages someone — which is B3's B-207. Without it, this trades a visible crash
   loop for a silent hang.**
2. **Making the DB Guaranteed (B-002) hard-reserves 4 GiB on state-1 that nothing else can borrow.**
   state-1 has 10 GB and currently reserves ~1.5 GiB, so there is room — but it removes slack that
   nats and the nightly dump were implicitly sharing. Worth it; the DB is the one pod whose eviction
   cannot be absorbed.
3. **Widening the edge tier (B-003) weakens a security boundary `placement.yaml:48-53` argues for
   deliberately** — that comment is explicit that the edge tier is "the device boundary — ingest and
   nothing else", and labelling the workers `tier=edge` blurs it. The alternative (keep the hard pin,
   change the PDB to `maxUnavailable: 1`, document edge-1 as non-drainable) preserves the boundary and
   costs a single-node SPOF for all ingestion. **This is a genuine security-vs-availability choice
   and I am not the right reviewer to settle it; it needs the lead and B3.**
4. **`maxReplicaCount: 6 → 4` (B-005 fix 2) reduces peak backlog-drain throughput by a third**, and
   makes the plan's headline "KEDA 1→6" claim (§1, §10, and the measured 1→3→4→5→6 in §15) no longer
   literally true — which matters for a graded write-up. **If the 1→6 figure must survive, take fix
   (1) alone — `PROCESSOR_DB_POOL_MAX=2` gives 12 connections at 6 replicas and keeps the demo** —
   and treat the ceiling reduction as the fallback.
5. **Negative priority on the sims (B-009) means a loaded cluster will preempt the load generator.**
   Correct in production, wrong during the P8 scaling demo where the sims *are* the experiment. Use
   `fc-load` at value 0 rather than −10 if the demo is the priority.
6. **Spot instances: do not.** The obvious further cut would take optimized compute from $224.84 to
   ~$70/month. I am not recommending it: the optimized shape has **two** stateless nodes and B-010
   shows nothing pins fleet-api's replicas apart, so a single Spot reclamation can take both. Spot is
   only safe here *after* B-010, and never for the state node.
7. **The optimized shape stays single-AZ, which is zero fault tolerance.** That matches FABRIC and
   keeps transfer at $0, but a production deployment across 3 AZs adds ~$8/month and forces the data
   tier question §10 accepts as a known SPOF. Multi-AZ without database replication buys very little
   — the honest sequencing is: fix B-010, keep one AZ, and treat §13's "database HA/replication"
   exclusion as the thing that gates multi-AZ.

## Verdict on pre-seeded findings

**P-3 CONFIRMED — and the arithmetic is worse than the claim, in the one direction that matters.**
24 connections confirmed (6 × 4). **Where the claim was wrong: the ceiling is 50, not 100** — the
pinned image's tune script derives `max_connections = 50` from the 4Gi cgroup limit, verified by
dry-run. Total demand is 42/50 (84%) with one Grafana viewer, 44 with the nightly dump plus an apply,
and exhausted by a second browser tab. The amplification mechanism is confirmed **and it is a
data-loss path**, not merely a slowdown, because of A2's 25 s budget and absent DLQ. **On the rollup
half: PARTIAL, and I agree with A2** — every replica runs `rollup.run()` but the advisory lock means
only one executes, so the losers cost one round trip per 60 s, which is negligible. The rollup's real
contribution to saturation is not replica count: it is that the *winning* replica runs TRIPS scanning
6 hours of rpm plus a join over the full span, every 60 s, with `work_mem` at 5 MB and **no
`statement_timeout` configured anywhere in the repository** — a single-replica cost that grows with
fleet size, not with KEDA. Fix filed as B-005.

## Coverage

Reviewed in full: all 11 `deploy/k8s/base/*.yaml`, `overlays/kind/`, `deploy/kind/cluster.yaml`,
`deploy/k8s/README.md`.

Read as context for my fields only: `overlays/fabric/{kustomization,placement,site}.yaml` (C's — cited
where tier pinning interacts with my replica counts and PDBs); the processor/sim/API settings modules
and `vehicle-sim/app/main.py` (A2/A4's — cited for SIGTERM handling and pool sizing); all five
Dockerfiles (A4's — checked only that `sh -c "exec …"` and `python -m` make the app PID 1, so SIGTERM
is delivered; it is); `deploy/envoy/envoy.yaml` (A1's — only the admin listener address, for B-008);
the Grafana datasource (B3's — only its missing connection cap, which feeds P-3).

Could not assess: **actual memory and CPU consumption under load** — every right-sizing judgement
about *requests* is reasoned from the load model and the configuration, not measured. The place this
matters most is TimescaleDB: I can prove from the image that it *configures* ~1.75 GiB of headline
allocation against a 1Gi request, but not its steady-state RSS at 500 rows/s. A 30-minute run with
`kubectl top pod --containers` at 50 cars would settle every number in B-002, B-005 and the cost
model's sizing. Also unknown: whether `initdb` on a FABRIC `local-path` volume actually exceeds
B-001's 75 s budget (Stage 3 has never run), kind's control-plane taint behaviour (reasoned from
documentation, affects B-004's 50% odds but not the finding), and the `README.md:140` drain figure
(B-015 — flagged rather than guessed). `kubeconform`/`kubeval`/`kustomize`/`trivy` absent, so manifest
validation was render-correctness only. No kube context configured or created; `KUBECONFIG` never
set; `deploy/fabric/kubeconfig` never opened; no FABRIC or `fablib` call; `.venv-fabric/` never
activated; `secret.env` skipped (only `.example` listed, not opened); nothing edited or written.
