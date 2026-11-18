# review/findings.md — triaged master (Phase 1 gate)

8 reviewers, ~8,000 lines, 87 tracked files. Raw records per agent in `findings-{A1,A2,A3,A4,B1,B2,B3,C}.md`.
Severity rubric and ownership map in `00-inventory.md` §6–§7. **Nothing fixed yet.**

## Counts after dedup

| Severity | Count |
|---|---|
| **CRITICAL** | **4** |
| **HIGH** | **46** |
| **MEDIUM** | **92** |
| **LOW** | **44** |
| **Total findings** | **186** |
| ACCEPTED-RISK (not escalated) | 7 |

Per team: A1 17 · A2 25 · A3 20 · A4 37 · B1 16 · B2 14 · B3 22 · C 32 (+ merges below).
All 10 pre-seeded findings adjudicated: **9 CONFIRMED** (4 understated), **1 REFUTED** (P-10).

## Pre-seeded verdicts

| | Verdict | Outcome |
|---|---|---|
| P-1 NATS+DB co-located on state-1 | **CONFIRMED** | → B-105; **and B-101 CRITICAL beyond the claim** (the *backup* is also there) |
| P-2 `DiscardPolicy.OLD` silent loss | **CONFIRMED, understated** | → A-006 / A-101 / B-103. Loss is *camouflaged*: `processor_consumer_pending` **falls** during loss, so KEDA scales **down** mid-loss |
| P-3 KEDA 1→6 × pool 4 = 24 conns | **CONFIRMED, worse** | → B-005. Ceiling is **50, not 100** (`timescaledb-tune` derives it from the 4Gi limit); 42/50 used at steady state |
| P-4 ingest HPA on CPU | **CONFIRMED, worse** | → B-108. Wrong signal **and** its whole dynamic range is spent between N≈140 and N≈280, at 7% of the node |
| P-5 rollup 6 h rescan | **CONFIRMED, worse** | → A-105 / B-104. **43–86 M rows/pass, not ~10.8 M**; the cap is at or below the 50-car target |
| P-6 `SUMMARY` row counting | **CONFIRMED, worse** | → A-205. Two scans not one, **plus `FLEET`'s 15-min window is 20× oversized** and the fix is one parameter |
| P-7 rollup on every replica | **CONFIRMED (fact), PARTIAL (cost)** | → A-121. Connection cost negligible; the real issues are A-102 and an unobservable `skipped` outcome |
| P-8 compression/retention absent | **CONFIRMED** | → A-106. Policy DDL exists **only** in the plan document |
| P-9 `chunk_time_interval` 1 day | **CONFIRMED** | → A-111 |
| P-10 `readings_vehicle_ts` redundant | **REFUTED** | **Do not drop it.** Four statements need `(vehicle_id, ts-range)` with no metric predicate, which `readings_pk` cannot serve (no index skip-scan in PG16). The real gap is the *opposite*: **no metric-leading index exists**, which is the root of P-5 |

## Conflicts resolved

1. **B-005 vs the plan's "KEDA 1→6" headline.** B1 offered `maxReplicaCount: 6→4`; B2 instead wanted
   `minReplicaCount` raised and `lagThreshold` lowered. **Resolution: take B1's fix (1) only —
   `PROCESSOR_DB_POOL_MAX=2`** (12 connections at 6 replicas, 30/50 total) **plus B2's trigger
   changes.** Do **not** lower `maxReplicaCount`: it preserves the §1/§10/§15 demo claim at no cost.
2. **B-001 (delete the DB livenessProbe) depends on B-207 (no Prometheus/alerts).** B1 flagged this
   explicitly. **Resolution: sequenced, not conflicting — B-207 lands first or in the same batch**,
   otherwise this trades a visible crash loop for a silent hang.
3. **B-003 (widen the edge tier) vs `placement.yaml:48-53`'s deliberate security argument.** B1
   explicitly deferred to the lead. **Resolution: split.** B-107's certificate-SAN fix is unambiguous
   and proceeds; the tier-widening is deferred to the sign-off queue.
4. **"Add PDBs to the StatefulSets."** B1 argues *against*: `minAvailable: 1` on a 1-replica workload
   converts B-004's silent failure into a drain that blocks forever. **Resolution: recorded as an
   explicit do-not-fix** (likewise B-016: Grafana's missing PDB is a feature).
5. **A-A02 (A1: revocation staging is defensible) vs B-203 (B3: revocation is unbuildable).** Both are
   right about different things — the short-cert compensating control *is* real, but `cert_fp` is never
   populated so the denylist cannot be built against it. **Resolution: B-203 stands as HIGH with
   B3's fix (key on `vehicle_id`, which *is* known); A-A02's note is attached to it.**
6. **A-011 (A1: full Envoy listener hardening) vs B-110 (B2: circuit breakers).** Different config
   blocks, complementary. Both stand; fix together.
7. **A2's `shared_buffers` assumption vs B1's measurement.** B2 assumed ~2.5 GB; B1 proved
   `shared_buffers = 1GB` at the 4Gi limit. **B-104's cache-thrash conclusion is therefore stronger
   than B2 stated.** No change to severity.

## Merged duplicates

| Dropped | Into | Why |
|---|---|---|
| A-114 (A2, unbounded `ts`) | **A-004** | Same defect; A1 owns the shared-model fix |
| A-125 (A2, Dockerfile layer order) | **A-319** | A4 owns the cross-cutting Dockerfile pass |
| A-219 (A3, transitive dep pinning) | **A-017** | One finding covering all four services |
| A-010 (A1, Envoy SDS) | **B-202** | Same cert-expiry defect; A-010's SDS fix is the recommended remedy |
| B-204 (B3, `:dev` tag) | **C-001** | C owns the `fc.sh`/`fleetctl.py` half; B3's `imagePullSecrets`/pull-policy content folded in |
| B-224 (B3, password in argv) | **C-028** | C owns `fleetctl.py` |

## Clusters — fix and review together

- **CL-1 Grafana exposure** — **A-201** (web-ui embeds the unscoped dashboard on owner pages) +
  **B-201** (anonymous Admin over a superuser datasource → arbitrary SQL, `DROP TABLE`,
  `COPY FROM PROGRAM`) + **B-210** (dashboard has no owner predicate) + **B-221** (`ALLOW_EMBEDDING`
  is origin-unscoped) + **A-336** (Compose publishes it on all interfaces) + **B-106** (NodePort
  reaches it without the tunnel) + **B-211** (datasource role) + **B-225** (`allowUiUpdates`).
  *Two CRITICALs and the project's only authorization boundary.*
- **CL-2 JetStream data loss** — **A-101** (no DLQ; ~25 s outage destroys telemetry) + **A-006**
  (`DiscardPolicy.OLD`, unobserved) + **B-103** (replay window collapses as 1/N) + **A-A03**
  (the SPOF's justification is circular as configured).
- **CL-3 header-less admin** — **A-203** (CSRF on the one write) + **B-208** (`podSelector: {}` →
  8081) + **A-202** (the flag defaults open).
- **CL-4 migration 004** — **A-106** + **A-111** + **A-103** + **A-104/A-105** + **A-108** + **A-127**
  + **B-201/B-211** role split. One migration, one review.
- **CL-5 image provenance** — **A-318** (build: floating tags) + **B-212** (deploy: moving Envoy tag,
  `IfNotPresent`) + **C-001** (`:dev` never published).
- **CL-6 web-ui runs as root** — **A-317** (Dockerfile has no `USER`) + **B-213** (manifest adds
  capabilities back).
- **CL-7 observability absent** — **B-207** (nothing scrapes anything) + **B-217** (1 of 4 dashboards)
  + **B-216** + **A-124** (metrics wrong even once collected) + **A-325** (sim counters) + **A-012**
  (no access log anywhere) + **A-A04**.

## CRITICAL (4)

| ID | Location | Finding |
|---|---|---|
| **A-101** | `stream-processor/app/main.py:139-145` | Every exception takes one `nak(delay=5)` path; `max_deliver: 5` = **~25 s of total retry budget**, after which JetStream drops the message forever. The `TELEMETRY_DLQ` §6.2 specifies **does not exist**. A routine DB pod restart permanently destroys in-flight telemetry and **bypasses the JetStream replay that is the entire stated justification for accepting the single-replica data tier**. |
| **A-201** | `web-ui/public/app.js:325-332` | The vehicle page embeds `/grafana/d/fc-fleet-overview` for **every role including `owner`**, and that dashboard has no owner predicate — so an owner sees every other owner's open alerts with `detail`, plus a picker enumerating every vehicle ID. A live, default-on bypass of the only authorization mechanism in the system. |
| **B-101** | `pg-backup.yaml:9-17` + `placement.yaml:122-134` | The 20Gi backup PVC is `local-path` and the CronJob is pinned `tier: state`, so **the backup binds on the same node and disk as the database**. §10 says "a node loss on state-1 means restore from the pg-backup CronJob." The documented RPO is not 24 h, it is ∞. |
| **B-201** | `grafana.yaml:58-61` + `timescaledb.yml:8,16` | Anonymous `Admin` over a datasource authenticating as the **Postgres superuser and table owner** → arbitrary SQL via Explore, full bypass of the `owner_id` predicate, `DROP TABLE readings`, and `COPY ... FROM PROGRAM` for **code execution in the `timescaledb` pod**. |

## HIGH (46)

**A1 — ingest boundary (6).** `A-001` `batch_id` charset unconstrained → CRLF injection into NATS
headers (`Nats-Rollup: all` would purge the stream; only an unasserted server default prevents it) ·
`A-002` `vehicle_id` unconstrained → NATS **subject** injection; a space stores a batch under another
vehicle's subject · `A-003` whole body read into memory before any auth/validation/size check; ~80 MB
OOMKills a 256Mi pod · `A-004` `ts` unbounded → one wrong clock creates a chunk per day, permanently
uncompressible, **and defeats `readings_pk` idempotency** · `A-005` the sim mints a fresh `batch_id`
per retry, so `Nats-Msg-Id` dedup — one of §6.2's three exactly-once mechanisms — is **inert** ·
`A-006` `DiscardPolicy.OLD` deletes unacked data while ingest returns 202, unobserved.

**A2 — processor & SQL (7).** `A-102` session-scoped advisory lock leaks on any statement error,
silently stopping **all** rollups for up to an hour · `A-103` `alerts_one_open` omits `severity`, so
the critical overheat alert **can never fire** for a slow thermostat failure · `A-104` the sliding
TRIPS window manufactures ~40,000 phantom trip rows/day at 50 cars, corrupting `distance_today_km` ·
`A-105` TRIPS cannot complete in its 60 s interval past ~200 vehicles (43–86 M rows/pass) · `A-106`
compression and retention — §6.4 calls them "mandatory" — are **entirely absent** · `A-107`
`weak_battery` never auto-closes; a parked healthy car pins it open forever · `A-108` the
`dtc_events` upsert can never conflict → ~2.1 M rows/day at 50 cars, in a table nothing reads.

**A3 — fleet-api (3).** `A-202` `allow_dev_identity` **defaults to `True`** — the flag that disables
all authentication is open by default · `A-203` a credential-less request is authorized as **admin**;
`POST /alerts/{id}/ack` is a CORS-simple request, so any page an operator visits can mass-ack the
fleet · `A-204` no `statement_timeout`, 4-connection pool, and an unauthenticated 24-hour 864k-row
query — a read-side DoS that stalls ingestion.

**A4 — sim, shell, build (5).** `A-301` Compose publishes **unauthenticated NATS** and Postgres on all
host interfaces · `A-302` `verify` never compares anything and always exits 0 — the Stage 0/2 exit
gate cannot fail · `A-303` the ordinal claim is a tombstone not a lease; a killed sim leaks its
identity permanently · `A-304` the exhaustion error advises raising a cap the DB seed does not
support → FK violation → silent total data loss at 202 · `A-305` sampling and forwarding share one
coroutine, so **~80% of an outage window is never generated** — the §6.5 backfill demo is sparse.

**B1 — resources (5).** `B-001` the exec `pg_isready` liveness probe **kills the DB during crash
recovery** (75 s budget) — a permanent crash loop on the event that causes it · `B-002` 1Gi request /
4Gi limit while the image tunes `shared_buffers = 1GB` from the **limit** → most-evictable pod on
state-1 · `B-003` the ingest PDB makes `drain edge-1` hang forever and protects nothing in the drain
the plan tests · `B-004` the README's own PDB verification step can **permanently wedge the data
tier** on kind (50% odds) · `B-005` 24 connections against an effective `max_connections` of **50**;
exhaustion makes KEDA add writers to a saturated DB.

**B2 — topology (6).** `B-102` `local-path` enforces no capacity, so §6.4's clean failure cannot occur
— the real wall is the **node** filesystem at ~day 12-14, taking DB + buffer + every backup together ·
`B-103` replay window collapses as 1/N (2.8 h at 500 vehicles, 17 min at 5,000) · `B-104` three
fixed-interval O(N) rescans touch ~600× the rows/s the write path writes — **the 500-vehicle wall is
a read-path wall** · `B-105` the buffer writes to the disk the database is waiting on; undamped
positive feedback · `B-106` *escalated AR* — the NodePort DaemonSet means two accepted risks rest on a
tunnel-only premise that **nothing enforces** · `B-107` the device path is welded to one node by a
certificate SAN list; failover is offered by the platform and forbidden by the cert.

**B3 — security (6).** `B-202` *escalated AR* — the ingest cert expires at day 90 with green pods and
green `tcpSocket` probes; nothing performs the rollout the comment assumes · `B-203` revocation does
not exist **and cannot** — `cert_fp` is never populated, and no NetworkPolicy permits the DB hop ·
`B-205` no Pod Security Standards; `runAsNonRoot` appears **nowhere** · `B-206` all 11 workloads use
the `default` SA with an auto-mounted API token; **zero** RBAC objects exist · `B-207` everything is
instrumented and **nothing is collected** — no Prometheus, no alerts, so every documented silent
failure is unmonitored · `B-208` `podSelector: {}` → fleet-api:8081, where a header-less request is
admin, for a scraper that does not exist.

**C — FABRIC (8).** `C-001` the five images are pinned to `:dev`, which **nothing in the repo
publishes** and CI never pushes — the pipeline cannot start · `C-002` `deploy_app` checks no rollout,
so `up` prints `done` and exits 0 on a dead cluster · `C-003` `Config.lease_days = 14` is **dead
code**; the slice gets FABRIC's 24-hour default · `C-004` `remote()`'s `check=True` checks nothing;
the installer pipe's failure costs 600 s before a misleading error · `C-005` a failed agent and an
incomplete cluster are both `warn`-and-continue · `C-006` address assignment is positional on
`get_nodes()` ordering → wrong IP baked into the cert SANs · `C-007` `reset` destroys the Secret but
not PGDATA, so the next `up` mints a password Postgres ignores · `C-008` **no cleanup on any failure
path after `submit()`** — 14 routes to exit leave 5 VMs holding quota; Ctrl-C during submit provisions
unattended.

## MEDIUM (92) — by owner

**A1 (8):** A-007 malformed-JSON → 500 not 400 (and uncounted, and the sim retries forever) · A-008
the 503 contract is unreachable in k8s *(⚠ public behaviour)* · A-009 `update_stream` resets unowned
fields on every restart · A-011 no timeouts/body cap/rate limit/circuit breakers on the
internet-facing listener · A-012 a successful ingest and a failed handshake both log **nothing** ·
A-013 the insecure path is bounded in code and invisible in operation · A-014 `dtcs` uncapped →
14,000 serial round-trips in one transaction · A-015 the CN is extracted by substring search, not DN
parsing.

**A2 (12):** A-109 `WEAK_CHARGING`'s exact-timestamp join breaks on real hardware + wrong severity ·
A-110 the whole rollup pass is one transaction (alert latency = pass duration; blocks autovacuum) ·
A-111 chunk interval · A-112 `ack_wait` vs a serial 100-message loop with no keepalive · A-113 FK
violation treated as retryable · A-115 backfilled alerts are auto-closed before anyone sees them ·
A-116 three defects from hardcoding 1 Hz (span≠sustained; "trapezoidal" is rectangular) · A-117
`ended_at` never NULL; 180 s split off by one · A-118 `overrev` is auto-closed but **never opened** ·
A-119 `dtc` alerts open every sample and never close, blinding the vehicle to later codes · A-120
`gather` orphans a task while the pool closes · A-127 *escalated AR* — the processor holds
`DROP`/`TRUNCATE` on every table, and no phase schedules a least-privilege role for it.

**A3 (8):** A-205 two unbounded scans per SUMMARY + a 20× oversized FLEET window · A-206
`open(wait=True)` contradicts its own comment and CrashLoopBackOffs on a slow DB · A-207 every 5xx is
invisible to metrics and logs · A-208 a numeric input laundered through a string into a SQL interval ·
A-209 no CSP, and the `X-Frame-Options` comment reasons backwards · A-210 a working default DB
credential in the settings module · A-211 no pagination; the inbox can peg at its own cap *(⚠ API
contract)* · A-212 alert `detail` fetched to the browser and discarded; `dtc_events` has no read path.

**A4 (23):** A-306 buffer is in-memory, not the on-disk ring §6.5 specifies · A-307 `SIM_BATCH_SECONDS`
fallback is the pre-§14 value that blew the SLO · A-308 no `restart:` policy anywhere · A-309 `nuke`
has no confirmation · A-310 an HTTP-date `Retry-After` kills the process · A-311 the recovery drain is
unthrottled (1M readings at once) · A-312 no numeric validation → `make-ca.sh abc` silently issues
**zero** certs and exits 0 · A-313 the sim logs "injecting fault" for a fault it did not inject ·
A-314 `fc.sh fault` silently resets the fleet 50→3 · A-315 `.dockerignore` omits the private-key
directory · A-316 keys created world-readable, tightened only at the end · A-317 web-ui runs as root ·
A-318 every base image is a floating tag · A-319 layer order defeats the dependency cache in all four
Python services · A-320 CI never imports a single service entrypoint · A-321 `fc.sh psql` breaks in
any non-TTY and leaks the password via argv · A-322 an unrecognised subcommand exits 0 · A-323
`k8s-deps` is not re-runnable (3 breaks) · A-324 the documented test command cannot work on a fresh
clone · A-325 the sim's metrics are collected by nothing, and the code comment says otherwise ·
A-326 side-effecting properties make the physical model a random walk (measured r = 0.852 where 1.000
is implied) · A-336 *escalated AR* — anonymous-Admin Grafana published on all host interfaces under
Compose, with no bastion equivalent · A-339 *escalated gate* — `make test` cannot test the matrix the
Stage 1 exit criterion names.

**B1 (7):** B-006 no readinessProbe → a rollout reports success while nothing consumes · B-007 no
`terminationGracePeriodSeconds`; the unprocessed remainder of a fetch is never naked · B-008 no
`preStop` anywhere; Envoy hard-kills in-flight mTLS · B-009 all ten workloads Burstable with flat
priority, so the load generator outranks nothing · B-010 `replicas: 2` with no spread constraint ·
B-011 the sims have no probes and no volume for the buffer · B-012 *escalated AR* —
`concurrencyPolicy: Forbid` with no deadline silently stops every future backup.

**B2 (7):** B-108 P-4 · B-109 KEDA's control loop conflates capacity with recovery; `minReplicaCount:
1` guarantees zero headroom · B-110 no circuit breakers → 1024 requests queue into one uvicorn ·
B-111 state-1 is labelled but never **tainted**, so data-tier isolation is a convention · B-112 the
ingress DaemonSet puts a pod on the two most constrained nodes for a benefit never realised · B-113
the 2 s batch interval is a latency decision whose cost lands on commits/s · B-114 Grafana's
datasource has no `maxOpenConns`, so a read-path config becomes a write-path data-loss trigger.

**B3 (9):** B-209 NATS has **no authentication at all** on 4222 or 8222 · B-210 dashboard has no owner
predicate · B-211 exporter and Grafana both authenticate as superuser · B-212 `v1.32-latest` is a
moving tag with `IfNotPresent` — neither reproducible nor patched · B-213 web-ui manifest adds
capabilities back · B-214 a **10-year** root CA key in the same namespace as all 11 workloads ·
B-215 8 panels × raw `readings` × 5 s refresh against the write-path DB · B-216 the lag gauge freezes
silently on error, guaranteeing its future alert never fires · B-217 one of four dashboards, and
Pipeline Health is unbuildable.

**C (18):** C-009 adopts a slice in any state, and cannot see `Dead`/`Closing` so it may create a
duplicate · C-010 `renew --days 14` renews for 13; `--days 1` issues a **modify**; renewing can
*shorten* · C-011 lease expiry never surfaced; `status` swallows it in a bare `except` · C-012
`configure_network` mutates all five nodes on `tunnel` and `kubeconfig` too · C-013 `--only` typos
silently run nothing and exit 0 · C-014 the **cluster join token is printed in full to stderr** on a
config mismatch · C-015 the kubeconfig is created world-readable; the existing `icacls` hardening is
not applied to it · C-016 the limit pre-check covers RAM only and `IndexError`s on its own legibility
path · C-017 `render_overlay` only *warns* on a missing placeholder, then deploys · C-018 **no
timeout on any subprocess or `node.execute`** · C-019 RKE2 unpinned while the file encodes
v1.36-specific facts · C-020 `"edge-1"` hardcoded and `cfg.control` positional, so the `Config.nodes`
edit both READMEs invite tracebacks · C-021 nothing verifies the `nginx` IngressClass that `fc.sh`
documents as failing silently · C-022 sealed-secrets is mandated, never installed, and collides with
the imperative Secret · C-023 no retry/backoff/site-fallback anywhere; `pick_site` is random so
`check` does not predict `up` · C-024 "slice not found" detected by substring-matching an exception
message · C-025 the fleet size is hardcoded in a committed template, so `up --only app` reverts a
scale-up · C-026 the tunnel command hardcodes `ubuntu@`.

## LOW (44)

A1: A-016, A-017, A-018 · A2: A-121, A-122, A-123, A-124, A-126 · A3: A-213–A-218, A-220, A-221,
A-222 · A4: A-327–A-335 · B1: B-013, B-014, B-015, B-016 · B2: B-115 · B3: B-218–B-223, B-225 ·
C: C-027, C-029–C-033. Detail in the per-agent files. Per Decision 3 these are **listed only**, fixed
only if trivial.

## ACCEPTED-RISK register (7, not escalated)

| Item | Documented | Remediated | Note |
|---|---|---|---|
| `INGEST_ALLOW_INSECURE_IDENTITY=true` (Compose) | §16 step 3 | P2 | **Better than documented** — the k8s default is already `false` in both the settings class and the manifest. But A-001/A-002 are independent of the flag and cost two lines each |
| Narrow `(metric, value)` rows | §5.2 | n/a — deliberate | Right call. Note it currently pays its storage cost and collects none of the compression benefit, because A-106 has not landed |
| `vehicles_revoked` index with no consumer | §7.2, §16 item 6 | P2 | Index is correctly shaped for the §7.2 refresh; implementing it also closes A-113 |
| The hand-rolled scope predicate standing in for RLS | §5.3, §6.6 | P3 | **Audited: all seven statements hold**, including `ACK`'s critical `vehicles` join. Two notes for P3: the API role is *already* the table owner, so the RLS migration must ship with a non-owner role or enforce nothing; and `SET LOCAL` needs a transaction block `_fetch` does not provide |
| Drop-on-400/403/413 in the sim | §6.5 | n/a — deliberate | Correctly implemented. Riskier than assumed only because the counter is unobservable (A-325) and a sustained 403 discards 100% of a vehicle's data silently |
| Single-replica data tier as a deliberate SPOF | §10, §12 | pg-backup P4, restore drill P8 | Accepted, and stated up front. **But A-101 converts it from an availability risk into a data-loss risk at a 25-second threshold, and B-101 puts the backup on the same node** |
| Namespaced `Issuer` not `ClusterIssuer` | `certs.yaml:8-13` | not scheduled | Reasoning sound; the unstated cost is B-214's 10-year root key co-resident with all 11 workloads |

## Do-not-fix (recorded so they are not "corrected" later)

- **No PDB on either StatefulSet** (B-004) — `minAvailable: 1` on a 1-replica workload blocks drains
  forever. Fix the README instead.
- **No PDB and 1 replica for Grafana** (B-016) — deliberate and correct; `emptyDir` likewise.
- **Do not drop `readings_vehicle_ts`** (P-10 refuted) — four statements require it.
- **No CRL in Envoy** (A-A02) — the 24-hour cert lifetime is what makes CRL/OCSP unnecessary, exactly
  as §7.2 argues.
- **Keep the rollup loop on every replica** (A-121) — it preserves statelessness; add a
  `last_success` gauge instead of leader election.

## Architectural sign-off queue → asked at the gate

1. **Data-tier placement** — B-101 (move pg-backup off state-1), B-105 (move NATS off state-1), B-111
   (taint state-1). Contradicts `nats.yaml:5`'s documented "deliberate single point of failure" and
   edits `placement.yaml`.
2. **Write-path failure semantics** — A-006/B-103 (`DiscardPolicy.NEW`), A-101 (DLQ + error
   classification), A-008 (decouple ingest readiness from NATS). Changes what a device sees (202 →
   503) and invalidates parts of §6.2.
3. **Stage-0 security defaults** — B-201/A-201 (Grafana → Viewer + dashboard scoping), A-202/A-203
   (dev-identity default and the ack write), B-208, B-205 (PSS). The Grafana item touches the Stage 0
   exit criterion.
4. **Migration `004` scope** — A-106, A-111, A-103 (alert semantics change), A-104/A-105 (new
   `rollup_state` table), A-108, plus the least-privilege roles for B-201/B-211/A-127.

**Proceeding without sign-off** (recorded here, reversible): B-107's certificate-SAN fix alone, with
B-003's tier-widening deferred to REPORT.md §6; B-001 sequenced after B-207; A-211's pagination change
deferred to §6 as an API-contract change rather than applied.

## Baseline (unchanged, `00-inventory.md` §3)

62 unit tests pass · both overlays render (48/47 resources) · Envoy config validates · lint/type **N/A
— none configured**. Nothing that passed may fail after Phase 2.
