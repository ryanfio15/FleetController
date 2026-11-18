# findings-B3 — cluster security, NetworkPolicy, RBAC/PSS, images, observability

Reviewer B3. Owns security posture, NetworkPolicy, RBAC/PSS/securityContext, image provenance and
size, observability and its cost. Rendered `overlays/kind` offline (48 resources, matches baseline).
**trivy unavailable — no CVE data in this report.**

## CRITICAL

### B-201 — anonymous Grafana Admin over a datasource authenticating as the Postgres superuser
`deploy/k8s/base/grafana.yaml:58-61` + `deploy/grafana/provisioning/datasources/timescaledb.yml:8,16`

`GF_AUTH_ANONYMOUS_ENABLED=true` with `GF_AUTH_ANONYMOUS_ORG_ROLE=Admin`, and the only datasource
authenticates as `${FC_DB_USER}` = `POSTGRES_USER` — the TimescaleDB **superuser and table owner**.

An unauthenticated visitor to `/grafana` gets Grafana Org Admin, and Org Admin can use **Explore** to
run arbitrary SQL against that datasource. That is: read every owner's data (bypassing the
`(whole_fleet OR owner_id = ...)` predicate that is the project's *only* authorization mechanism),
`DROP TABLE readings` (total data loss), bypass RLS entirely because the role owns the tables (§5.3
says so explicitly), and `COPY ... FROM PROGRAM` for **command execution inside the `timescaledb`
pod**. The datasource file's own comment ("P3 splits out a read-only grafana role") acknowledges half
of it. The plan documents anonymous Grafana as a Stage-0 tradeoff — but as *read-only dashboards
behind a bastion tunnel*; the actual blast radius is superuser SQL and RCE on the single, unreplicated
data tier. **ESCALATED from ACCEPTED-RISK; I concur with A3's A-201 and would go further.**

**Fix — two lines, both cheaper than the planned P3 remediation:** `GF_AUTH_ANONYMOUS_ORG_ROLE:
Viewer` (still satisfies the Stage-0 exit criterion verbatim — a panel renders for an anonymous
browser; Viewer cannot open Explore or edit a datasource), and a least-privilege DB role —
`CREATE ROLE grafana_ro LOGIN; GRANT pg_read_all_data TO grafana_ro;` in a new migration, plus a
fourth Secret key, with `timescaledb.yml:8,16` repointed.

**Verify:** render and confirm `Viewer`; as an anonymous user confirm `/grafana/explore` → 403 and
`POST /grafana/api/datasources` → 403; and `SELECT 1 FROM pg_roles WHERE rolname=current_user AND
rolsuper` returns zero rows from the datasource connection.

## HIGH

### B-202 — the ingest server certificate expires at day 90 with green pods and green probes
`deploy/k8s/base/certs.yaml:60-99` (esp. :79-80) with `ingest.yaml:105-114`

90-day cert with `renewBefore: 720h`, and the file's own comment states "Envoy reads a `filename` data
source once at config load and does not hot-reload it." Nothing restarts the ingest pods when
cert-manager rewrites the Secret at day 60, so Envoy keeps serving the old leaf from memory until day
90, then **fails every TLS handshake** — and both probes are `tcpSocket` on 8443, which succeeds at
the TCP accept *before* the handshake. The entire device ingest path dies at a predictable date with a
green pod, green probes, zero restarts and no alert; the sims buffer, then silently drop at their ring
cap. Exactly the class §14's "latency floors" lesson warns about: a wait/expiry that is never an error
condition. The comment reasons correctly that short certs would force a daily rollout, but does not
notice that 90-day certs force a *90-day* rollout nobody performs. **(A1 reached the same conclusion
as A-010 from the SDS angle.) ESCALATED from ACCEPTED-RISK: this is an accepted risk whose mitigation
does not exist, not a tradeoff.**

**Fix:** convert Envoy's `tls_certificates` to SDS with `watched_directory: {path: /etc/envoy/tls}` —
the only fix needing no restart; or as a stopgap `reloader.stakater.com/auto: "true"` on the
Deployment. Add a cert-expiry alert once B-207 lands.
**Verify:** delete `ingest-server-tls` to force reissue, then confirm a new handshake succeeds
**without** the ingest pod restarting (`restartCount` unchanged); it fails today.

### B-203 — certificate revocation does not exist and, as built, cannot
`services/ingest-api/app/identity.py:21-46` + `settings.py:13-37` + `db/migrations/001_init.sql:20-22`
+ `networkpolicy.yaml:50-83`

`identity.py` parses `cert_fp` out of the XFCC header and never checks it; `settings.py` has no DB
DSN, so ingest-api **has no database connection at all**; the `vehicles_revoked` partial index on
`cert_fp` is built and nothing queries it; and **`cert_fp` is never populated**, because certificates
are issued out-of-band by cert-manager-csi-driver rather than by a fleet-api signing flow, so there is
no point at which a fingerprint is recorded. §7.2's entire justification for skipping CRL/OCSP is
"short-lived certs **plus** an ingest-side denylist" — only the first half shipped. A compromised
vehicle key is valid for up to 24 hours with no mechanism to stop it, and the §8.1 row "Revoked cert →
403" is untestable. **Secondary trap:** the first attempt to implement it will hang, because no
NetworkPolicy permits `ingest → timescaledb:5432` (ingest's egress is nats-only; timescaledb's ingress
omits ingest) — a psycopg connect timeout that reads as a database fault.

**Fix:** key the denylist on **`vehicle_id`** (which *is* known — it equals the CN and the pod name)
rather than `cert_fp`: add `INGEST_DB_DSN`, a 60 s-refreshed `set[str]` of
`vehicle_id WHERE revoked_at IS NOT NULL`, and a step-2 check per §6.1. **Add the two NetworkPolicy
halves in the same commit.** Keep `cert_fp` for when a real signing flow exists.
**(A1's A-A02 assessed the staging as defensible on short-cert grounds; this finding is the sharper
read — the compensating control is real but the denylist is not merely deferred, it is unbuildable
against a column nothing populates. Keying on `vehicle_id` is the fix.)**
**Verify:** `UPDATE vehicles SET revoked_at = now() WHERE vehicle_id='sim-car-0'`; within 60 s that
sim's POSTs return 403 while sim-car-1 still gets 202.

### B-204 — the fabric overlay pins five images to a tag nothing publishes
`deploy/k8s/overlays/fabric/kustomization.yaml:17-30`

The comment says "Pin to a git SHA rather than a moving tag … `./fc.sh k8s-push` sets this," but the
committed values are `newTag: dev` for all five, **`./fc.sh k8s-push` does not exist** (no match
anywhere; `fc.sh` has `k8s-build`/`k8s-load` only), and `fleetctl.py:974-1000` substitutes only
`EDGE1_ADDR` and `NODE_CIDR` — it never rewrites a tag. Meanwhile `ci.yml:123-126` pushes
`type=sha,format=long`, `type=ref,event=tag` and `latest` — **it never pushes `:dev`**. So the overlay
asks five GHCR repositories for a tag that does not exist there: `ImagePullBackOff` /
`manifest unknown` on the first FABRIC deploy. Compounding: there is **no `imagePullSecrets` anywhere**
in base or overlay, and a brand-new GHCR package is private by default, so even a correct tag would
fail to pull. And because `imagePullPolicy` is unset and `dev` is not `latest`, the default is
`IfNotPresent` — so if `:dev` ever *is* pushed manually, a node that cached it never picks up a
re-push, which is precisely the "`kubectl describe` says what is actually running" problem the comment
claims to have solved. **(C filed the same defect as C-001 HIGH and owns the `fc.sh`/`fleetctl.py`
half; A4 flagged the `newTag: dev` vs `ci.yml:120-122` contradiction.)**
**Fix:** add the missing `k8s-push` and have it write `newTag: sha-<rev>` via `kustomize edit set
image`, or delete the aspirational comment and commit a real SHA tag per release. Add
`imagePullSecrets: [{name: ghcr}]` to each pod spec (or to the SA once B-206 lands) and document
making the five packages public.
**Verify:** `crane ls ghcr.io/ryanfio15/fleetcontroller/ingest-api | grep -x dev` returns nothing
today.

### B-205 — no Pod Security Standards, and `runAsNonRoot` appears nowhere
`deploy/k8s/base/namespace.yaml:1-11` and every workload

No `pod-security.kubernetes.io/enforce` label, no admission policy of any kind
(`ValidatingAdmissionPolicy`, Kyverno, Gatekeeper: **zero** matches repo-wide), and a grep for every
securityContext field across `deploy/` returns **exactly seven lines**: four `fsGroup` values and three
fields on web-ui. Across all 11 workloads: `runAsNonRoot` **nowhere**, `runAsUser`/`runAsGroup`
**nowhere**, `seccompProfile` **nowhere**, `capabilities.drop` only on web-ui,
`readOnlyRootFilesystem` only on web-ui, `allowPrivilegeEscalation: false` only on web-ui. ingest (both
containers), processor, fleet-api, nats, migrate and the postgres-exporter sidecar have **no
securityContext at all**.

The four Python services *do* run as uid 10001 (`USER app` in their Dockerfiles), but that is an
unenforced image-level property: no admission control asserts it, so a base-image change, a rebuilt
Dockerfile or a tampered registry tag silently yields root containers with full default capabilities
and an unsealed syscall surface, and nothing in CI or the cluster notices. `restricted` PSS would have
caught the three genuinely-root containers (B-213, B-222) at admission.

**Fix:** add to `namespace.yaml` — `pod-security.kubernetes.io/enforce: baseline`,
`audit: restricted`, `warn: restricted` (**baseline first so nothing breaks**; the audit/warn pair
tells you what restricted would reject). Then add to the four Python workloads: `runAsNonRoot: true`,
`runAsUser: 10001`, `allowPrivilegeEscalation: false`, `readOnlyRootFilesystem: true`,
`capabilities: {drop: [ALL]}`, `seccompProfile: {type: RuntimeDefault}`. timescaledb and migrate keep
root (the entrypoint drops privileges itself) but should still get `seccompProfile: RuntimeDefault` and
drop everything except `CHOWN`, `DAC_OVERRIDE`, `FOWNER`, `SETUID`, `SETGID`.
**Verify:** `kubectl kustomize … | grep -c runAsNonRoot` returns 0 today; after,
`kubectl label ns fleet pod-security.kubernetes.io/enforce=restricted --dry-run=server` reports exactly
the pods still needing an exemption.

### B-206 — all 11 workloads use the `default` ServiceAccount with an auto-mounted API token
every pod spec in `deploy/k8s/base/*.yaml`

No `serviceAccountName` anywhere, `automountServiceAccountToken: false` nowhere, and the rendered
overlay contains **zero** `ServiceAccount`, `Role`, `RoleBinding`, `ClusterRole` or
`ClusterRoleBinding` objects (47-resource render: 11 NetworkPolicy, 9 Service, 5 Deployment, 5
ConfigMap, 3 StatefulSet, 3 PDB, 2 Issuer, 2 Certificate, 1 each Secret/ScaledObject/PVC/Namespace/
Job/Ingress/HPA/CronJob). **Not one of these pods needs the Kubernetes API.** Handing each a bearer
token converts any code-execution foothold (e.g. the B-201 chain, which lands a shell in the
`timescaledb` pod) into an authenticated API client, and makes every pod a lateral-movement starting
point the moment anyone grants the `default` SA a permission — which is what happens the first time
someone needs one thing to list pods. Blast radius is small *today* and entirely a matter of nobody
having edited it yet.
**Fix:** `automountServiceAccountToken: false` on all 11 pod specs. Separately declare one
ServiceAccount per workload with the same setting and set `serviceAccountName`, so a future grant is
scoped to one workload instead of all of them (and so B-204's `imagePullSecrets` has somewhere to
live).
**Verify:** `kubectl exec deploy/processor -- cat /var/run/secrets/kubernetes.io/serviceaccount/token`
succeeds today and must return "No such file" after.

### B-207 — everything is instrumented and nothing is collected
repo-wide; `deploy/k8s/base/kustomization.yaml:16-33` lists no monitoring resource

Every service exposes metrics, Envoy republishes `/metrics` and `/stats/prometheus` on one scrape
target, a postgres-exporter sidecar runs, and NetworkPolicies open 9100/9101/9187 namespace-wide for a
scraper. **Nothing scrapes any of it.** No Prometheus, no `ServiceMonitor`/`PodMonitor`, no scrape
config, no `prometheus.io/scrape` annotation (zero matches in `deploy/`), no Alertmanager, no
`PrometheusRule`. `metrics-server` is installed for the HPA and is not a metrics store.

**Consequence: every documented silent failure in this project is unmonitored** — JetStream
`discard: old` dropping messages (§6.2), the PVC reaching the ~5-day wall (§6.4; the risk register §12
literally says "Alert on PVC >70%"), `processor_rollup_passes_total{outcome="error"}` meaning trips and
sustained alerts have stopped being derived, consumer lag, and `sim_readings_dropped_total`. §9 says
"Build this in Stage 0, not at the end" and lists four dashboards and four SLOs; **the collection tier
all of it depends on was never built**, which is why only one dashboard exists (B-217) and why the SLO
panels cannot be drawn. Also absent: any distributed tracing, despite §9 and P5 promising `traceparent`
propagation through NATS headers. **(A4 filed the sim-counter half as A-325; A1 filed it as A-A04.)**

**Fix:** `deploy/k8s/base/monitoring.yaml` with kube-prometheus-stack, or a single Prometheus
Deployment + 20Gi PVC + Alertmanager, a scrape config targeting the five metrics Services by label, a
second Grafana datasource of type `prometheus`, and a `PrometheusRule` with at minimum:
`nats_jetstream_stream_bytes / max_bytes > 0.8`; `kubelet_volume_stats_used_bytes{pvc=
"data-timescaledb-0"} / capacity > 0.7`; `rate(processor_rollup_passes_total{outcome="error"}[10m]) >
0`; `processor_consumer_pending > 500 for 10m`; `rate(sim_readings_dropped_total[5m]) > 0`; plus
B-202's cert rule. **NATS needs `prometheus-nats-exporter` added as a sidecar, since 8222 serves JSON,
not Prometheus text.**
**Verify:** 5 targets up, 6 rules listed; fill the stream past 80% and confirm the alert fires.

### B-208 — `podSelector: {}` → fleet-api:8081, where a header-less request is admin
`deploy/k8s/base/networkpolicy.yaml:245-252`

The second ingress rule allows **every pod in the namespace** to reach 8081, with the comment "the
Ingress is a published route, not a boundary. The boundary is the role check, and it applies
identically on both paths." **The role check does not hold:** `fleet-api/app/identity.py:73-86` falls
back to `default_role` when headers are absent, and `settings.py:42` sets `dev_role: str = "admin"`.
So a header-less GET from any pod in `fleet` is authorized as **admin** with `sees_whole_fleet()`.
Confirmed independently by A3 (A-203); recorded here as the flow-matrix verdict because the stated
justification is in my file. The rule exists to let a Prometheus scrape `/metrics` on the shared port
— **and there is no Prometheus**, so it currently grants cross-pod API access in exchange for nothing.
**Fix:** delete :245-252 now. When B-207 lands, re-add it scoped to
`podSelector: {app.kubernetes.io/name: prometheus}`, and move `/metrics` to a separate port and
Service as `ingest.yaml:32-48` already does for exactly this reason — **the asymmetry between the two
files is the tell.**
**Verify:** `kubectl exec deploy/web-ui -- wget -qO- fleet-api:8081/api/v1/vehicles` returns the whole
fleet today and must time out after.

## MEDIUM

- **B-209** `nats.yaml:79-88` + `networkpolicy.yaml:130-149` — NATS runs `-js -sd /data -m 8222`: **no
  authorization block, no user/password, no token, no TLS on 4222**, and the monitoring endpoint on
  8222 is unauthenticated. The only control on either port is a NetworkPolicy, and the 8222 rule is a
  two-element `from` list (`namespaceSelector: keda` **or** `podSelector: {}`) — an OR, so every pod in
  `fleet` can read `/varz`, `/connz`, `/jsz?config=true` and the full stream topology. Anything with
  network access to 4222 can subscribe to all telemetry, publish forged readings on `TELEMETRY.*`, or
  `$JS.API.STREAM.DELETE.TELEMETRY` the buffer — i.e. **the durable-replay story that is this
  architecture's entire redundancy claim has no authentication in front of it.** §15 notes two reasons
  that single control is fragile: "NetworkPolicy filters only *new* connections," and if the CNI ever
  stops enforcing, "every policy here silently passes." Defense in depth is one `-user`/`-pass` pair
  away. Fix: a `nats.conf` ConfigMap with an `authorization` block containing two users from a Secret
  (ingest: publish `TELEMETRY.>`; processor: subscribe + `$JS.API.>`), with the URLs composed from
  secretKeyRefs the way the DB DSNs already are; and split :143-149 into two `from:` blocks.
- **B-210** `deploy/grafana/dashboards/fleet-overview.json` — panels 1-4 and 13 carry **no owner
  predicate** (`count(*) FROM readings`, `count(DISTINCT vehicle_id) FROM readings`,
  `count(*) FROM alerts WHERE closed_at IS NULL`, `sum(distance_km) FROM trips`, and the open-alerts
  table selecting `vehicle_id, kind, severity, detail::text` for the whole fleet), and the `vehicle`
  template variable queries `vehicles` with no scoping — a picker enumerating **every vehicle ID in the
  system**. This is the dashboard half of A3's A-201: the web UI embeds this on every vehicle detail
  page, so an `owner` sees other owners' alert details and a full fleet roster. **Even with B-201 fixed
  to Viewer, the dashboard still leaks**, because the SQL is authored here rather than scoped at
  request time. Fix: add a hidden `owner` constant variable supplied by the iframe URL and append
  `AND vehicle_id IN (SELECT vehicle_id FROM vehicles WHERE ${whole_fleet:raw} OR owner_id =
  ${owner:sqlstring}::uuid)` to all six, mirroring `queries.py:6-20`. **Note this is a
  presentation-layer fix and a URL parameter is not an authorization boundary** — the durable answer is
  a read-only role per owner or Grafana data-source permissions, which is why B-201's role split should
  land first. Credit: the existing `${vehicle:sqlstring}` interpolation in panels 10-12 is the
  **correct** choice and is not injectable.
- **B-211** `timescaledb.yaml:112-125` + `timescaledb.yml:8` — both the postgres-exporter sidecar and
  Grafana authenticate as `POSTGRES_USER`. On whether composing `DATA_SOURCE_NAME` from three
  `secretKeyRef` values via `$(VAR)` is sound: **yes, as far as it goes** — expansion happens in the
  kubelet, so `kubectl describe pod` and `get -o yaml` render the literal `$(POSTGRES_PASSWORD)`, the
  password is stored once, and `sslmode=disable` is correct over loopback. The residual exposure is the
  same as for the two other DSNs built this way: the expanded string is in the container environment,
  so `/proc/<pid>/environ`, `kubectl exec env` and any crash dump carry it. **That is acceptable. The
  *role* is not** — a metrics exporter needs `pg_monitor` and nothing else, so a compromise of a
  sidecar whose only job is serving `/metrics` namespace-wide is a full database compromise, and it is
  the second consumer of a credential that should have exactly one holder. Fix: `GRANT pg_monitor TO
  fleet_exporter` and `GRANT pg_read_all_data TO grafana_ro` in a migration, two key pairs added, both
  consumers repointed; prefer the exporter's `DATA_SOURCE_URI`/`_USER`/`_PASS` triple over the single
  composed `DATA_SOURCE_NAME`.
- **B-212** `ingest.yaml:92` — `envoyproxy/envoy:v1.32-latest` is a **moving** tag that upstream
  repoints at every v1.32.x patch, and `imagePullPolicy` is set nowhere in the repo. Because the tag
  string is not exactly `latest`, Kubernetes defaults to `IfNotPresent`. **Worst of both:** the tag is
  not reproducible (two nodes joining a month apart run different Envoy builds, and `kubectl describe`
  cannot tell you which) **and** it is not patched (a node that cached the image at cluster build never
  re-pulls, so an Envoy CVE fix never arrives). This is the TLS-terminating component on the only
  externally-reachable port. Same pattern, lower stakes, on `nats:2.10-alpine`, `nginx:1.27-alpine` and
  the four `python:3.12-slim` bases (**A4 owns build-level consistency as A-318; the deployment-time
  consequence is mine**). Correctly pinned: timescaledb, grafana, postgres-exporter. Fix: pin Envoy to
  a concrete patch or, better, a **digest** — which makes `imagePullPolicy` moot and is the only form
  both reproducible and auditable. Add Renovate/Dependabot so pins are bumped deliberately.
- **B-213** `web-ui.yaml:79-89` with `services/web-ui/Dockerfile:5-10` — web-ui is the only workload
  with a container `securityContext` **and** the only one of five services running as **root**: the
  Dockerfile has no `USER` (`nginx:1.27-alpine` sets none), which is why the manifest has to add back
  `CHOWN`, `SETUID`, `SETGID` after dropping `ALL`. So the workload that got the most security
  attention has the weakest identity. `nginx.conf:10-12` even states the intent — "keeping off [a
  privileged port] means the container can be squeezed into a non-root securityContext later" — and
  port 8080 means the only thing still requiring root is the startup chown of two emptyDirs, which
  `fsGroup` solves. **(A4 filed the Dockerfile half as A-317.)** Fix: `USER nginx` (101) in the
  Dockerfile; pod-level `securityContext: {runAsNonRoot: true, runAsUser: 101, fsGroup: 101,
  seccompProfile: {type: RuntimeDefault}}`; reduce the container block to `capabilities: {drop: [ALL]}`
  with **no `add:`**; keep `readOnlyRootFilesystem: true`.
- **B-214** `certs.yaml:25-57` — the project root CA (RSA-4096, **10-year** `duration: 87600h`) is
  generated in-cluster and its private key lives in Secret `fc-ca-key-pair` **in the same namespace as
  all 11 workloads**. The file documents the choice (a namespaced Issuer avoids cert-manager's
  `--cluster-resource-namespace` confusion) and the reasoning is sound as far as it goes. The unstated
  cost: possession of that key mints a certificate for **any** `vehicle_id` for ten years — the whole
  device identity model — one `get secret` away from every pod. Nothing currently *has* that permission
  (B-206), so this is latent rather than live — but it means the first RBAC grant anyone writes in
  `fleet` has to be reviewed against a 10-year root key, and the B-201 chain already lands code
  execution in this namespace. The 10-year duration with no sub-CA also means **no rotation story short
  of reissuing every device cert.** Fix: move the root and the `fc-ca` Issuer into a dedicated
  `fleet-pki` namespace as a ClusterIssuer with `--cluster-resource-namespace=fleet-pki`, so no `fleet`
  workload can ever be granted read access by accident; or at minimum shorten to 2 years and introduce
  an intermediate.
- **B-215** `fleet-overview.json` (`refresh: "5s"`, panels 1, 10-12) — refreshes every 5 s and **every
  panel queries raw `readings`** rather than the `readings_1m` aggregate §5.2 builds specifically for
  this. Panel 1 runs `count(*) … INTERVAL '5 minutes'`; panels 10-12 select every row for the selected
  vehicles over the window (`multi: true`, default 15m). At 50 vehicles that is 150,000 rows counted
  and ~45,000 scanned **per panel per refresh, twelve times a minute**, against the single unreplicated
  database simultaneously absorbing 500 inserts/s. Because Grafana is anonymous, **one forgotten
  browser tab sustains that load indefinitely with nobody logged in.** After the §5.2 compression
  policy kicks in at 24h the same queries decompress chunks on every refresh. **(B2 filed the topology
  consequence as B-104.)** Fix: `refresh: 30s`; repoint 10-12 at `readings_1m` with
  `$__timeFilter(bucket)` and `avg` (at a 15-minute window the visual difference is nil and the row
  count drops ~60×); replace panel 1's `count(*)` with a Prometheus counter once B-207 lands.
- **B-216** `stream-processor/app/main.py:152-158` — `_publish_lag()` wraps `consumer_info()` in
  `except Exception: pass`, so any failure leaves `processor_consumer_pending` **frozen at its last
  value with no error signal.** A stale gauge is worse than an absent one: once B-207 adds
  `processor_consumer_pending > 500 for 10m`, a JetStream API failure both stops lag being observed
  *and* guarantees the alert never fires. The same call path is what KEDA independently polls over
  8222, so the two can disagree silently. **(A2 owns the file and filed the two companion defects as
  A-124 — every replica setting it identically so `sum()` reads 6×, and `processor_batch_duration_
  seconds` timing a whole fetch; I own the alerting consequence.)** All three mean the number the §9
  SLO and the KEDA scaling evidence rest on cannot currently be alerted on correctly. Fix: a
  `processor_lag_poll_errors_total` counter incremented in the `except`, logged at warning, alerted on;
  prefer a staleness-tolerant expression (`… and changes(…[10m]) > 0`) plus `absent_over_time()`.
- **B-217** `deploy/grafana/` — §9 specifies four dashboards: Fleet Overview, Vehicle Detail,
  **Pipeline Health (lag, throughput, error rate, replica count)**, Infrastructure. **Only Fleet
  Overview exists**, and the other three cannot be built from the one provisioned datasource, because
  lag, throughput, error rate, replica count, `ingest_requests_total{status}`,
  `processor_rollup_passes_total{outcome}` and the four §9 SLOs are all Prometheus series, not SQL.
  Pipeline Health is precisely the dashboard that would surface the failures in B-207, and its absence
  is why those failures are invisible rather than merely un-alerted. The dashboard is tagged `stage-0`
  — an honest label for where it stopped. Fix: after B-207, add a `prometheus` datasource and a
  `pipeline-health.json` with panels for pending, rows/s, requests by status, processor replica count,
  the p99 publish histogram against the 100 ms SLO line, and the sim drop rate; register it in
  `kustomization.yaml:75-77`'s generator.

## LOW

- **B-218** `networkpolicy.yaml:33-48` — `allow-dns` grants **every** pod UDP+TCP egress to
  kube-system:53. The comment correctly identifies this as the rule whose absence breaks a cluster most
  confusingly. The side effect: CoreDNS forwards unresolved queries upstream, so every pod has a
  working DNS-based exfiltration and C2 channel regardless of how tight the rest of egress is —
  **including `web-ui`, whose `egress: []` is otherwise exemplary and whose comment claims "nothing
  this container itself could be talked into fetching leaves the pod."** It can, 63 bytes per label.
  The standard caveat rather than a defect in the policy, but the comment overstates the guarantee.
  Fix: no change to the rule; amend the comment to say "nothing over TCP", and if the FABRIC CoreDNS
  ever gains an upstream forwarder, disable upstream recursion for `fleet` via a CoreDNS `view`.
- **B-219** `networkpolicy.yaml:143-149` — the KEDA allowance is one `from:` list with two sibling
  peers, which NetworkPolicy evaluates as a **union**, so it reads "KEDA's namespace **or** any pod in
  `fleet`" while the comment describes only the first half. Same shape, benignly, at :131-137 and
  :164-179 (both intended). The KEDA half is in fact **correct** — `fc.sh:179` installs KEDA from its
  release manifest into namespace `keda`, and `kubernetes.io/metadata.name` is apiserver-set, so the
  ScaledObject sees real lag — but a reader checking "can anything else reach 8222?" against the
  comment gets the wrong answer. Folded into B-209's fix.
- **B-220** `networkpolicy.yaml:72-76, 97-101, 182-185, 328-332` — four policies open metrics ports to
  `podSelector: {}` for a scraper that does not exist (B-207). Harmless in content (no credentials on
  those endpoints; Envoy's `/stats/prometheus` route is correctly exact-path-matched so the admin
  cluster is not exposed) but four grants purchased for nothing — and the `fleet-api` instance of the
  same pattern is a real hole (B-208). Fix: leave them, and narrow all five to the Prometheus
  podSelector in the same commit as B-207.
- **B-221** `grafana.yaml:64-65` with `services/web-ui/nginx.conf:30-36` — `GF_SECURITY_ALLOW_EMBEDDING:
  "true"` disables both `X-Frame-Options` and Grafana's `frame-ancestors` CSP **outright**, and
  `nginx.conf` deliberately sends no `X-Frame-Options` and no CSP at all (zero CSP matches repo-wide).
  The nginx comment reasons that the page *embeds* Grafana rather than being embedded and that both are
  same-origin — true for web-ui, but **`ALLOW_EMBEDDING` is not scoped to an origin, so any site can
  frame `/grafana`.** Combined with anonymous Admin (B-201) and an ingress reached at `localhost:30080`
  through the tunnel, any page open in the operator's browser can frame the Grafana admin UI, and a
  **DNS-rebinding attack against `localhost:30080` defeats origin checks entirely** — reaching a
  superuser SQL console. Low on its own; it widens B-201's blast radius from "anyone who can reach the
  tunnel" to "any website the operator visits while the tunnel is open", a materially larger population
  than "only reachable through the bastion tunnel" assumes. **(A3 filed the UI-side CSP as A-209.)**
  Fix: replace `ALLOW_EMBEDDING` with `GF_SECURITY_CSP_ENABLED: "true"` plus a `GF_SECURITY_CSP_TEMPLATE`
  containing `frame-ancestors 'self'` (same-origin framing keeps working, cross-origin stops); add
  `GF_SECURITY_COOKIE_SECURE`, `COOKIE_SAMESITE: strict`, `DISABLE_GRAVATAR: "true"`; add a CSP header
  to `nginx.conf` with `frame-ancestors 'self'; default-src 'self'`, which also makes the file's "no
  CDN" rule browser-enforced rather than conventional.
- **B-222** `migrate-job.yaml:40-45` and `pg-backup.yaml:45-73` — both override the timescaledb
  entrypoint's argv with `sh`, and that image's entrypoint only re-execs via gosu when the first
  argument is `postgres`. Neither sets `runAsUser`. So both run as **uid 0 with full default
  capabilities**: the migration job (which executes arbitrary SQL from a ConfigMap) and the nightly
  backup (which has a 20Gi PVC mounted and a `find … -delete`). `pg-backup.yaml:46` sets `fsGroup: 70`,
  which only matters for a process that is *not* root — a tell that the intent was non-root. Would be
  rejected by baseline/restricted PSS (B-205). Fix: `runAsNonRoot: true, runAsUser: 70, runAsGroup: 70,
  allowPrivilegeEscalation: false, capabilities: {drop: [ALL]}, seccompProfile: {type: RuntimeDefault}`
  on both; uid 70 is the image's `postgres` user and `psql`/`pg_dump`/`pg_isready` need no privilege.
- **B-223** `pg-backup.yaml:8-17, 60-73` — the nightly `pg_dump -Fc` of the entire fleet's telemetry is
  written **unencrypted** to a PVC that the fabric overlay places on `local-path` — a plain host
  directory on state-1. No encryption at rest, no checksum, no offsite copy, **no restore
  verification**, while `successfulJobsHistoryLimit: 3` means a silently failing job is visible only in
  Job history nobody reads. §12 says this backup is the entire recovery story for the deliberate
  single-node data tier and §10 says "a rehearsed restore in P8". **A backup that has never been
  restored and whose failure is unalerted is not yet a recovery story.** **(B2 filed the same-node
  placement as B-101 CRITICAL; B1 filed the `Forbid`-hang as B-012.)** Fix: pipe through `age` or
  `gpg --encrypt` with a recipient key from a Secret; add the job-failure alert when B-207 lands; add a
  weekly CronJob running `pg_restore --list` against the newest dump so corruption surfaces before it
  matters.
- **B-224** `deploy/fabric/fleetctl.py:961-971` — `ensure_db_secret()` correctly generates the password
  with `secrets.token_urlsafe(24)` and the docstring's "not written to disk" is accurate — but it is
  passed as `--from-literal=POSTGRES_PASSWORD={password}` in the kubectl argv, readable by any local
  user via `ps aux`/`/proc/<pid>/cmdline` for the lifetime of the call, and would land in shell history
  if run by hand as the overlay README instructs. The `kubectl()` helper does **not** echo argv when
  `quiet=True`, which it is here, so there is no log leak. **(C owns the file and filed it as C-028.)**
  Fix: build the Secret manifest in Python and pass it on stdin — the helper already supports it and
  `deploy_app()` already uses it.
- **B-225** `deploy/grafana/provisioning/dashboards/dashboards.yml:9` with `grafana.yaml:117-119` —
  `allowUiUpdates: true`, the dashboard JSON has `"editable": true`, and Grafana's state directory is an
  `emptyDir`. An anonymous Admin (B-201) can rewrite the provisioned dashboards; changes persist in
  SQLite until the next pod restart and then vanish — a confusing failure mode that contradicts the
  file's own "dashboards are files in the repository, not clicks in the UI". `updateIntervalSeconds: 10`
  also re-reads from disk every 10 s, so a UI edit and the file fight. Fix: `allowUiUpdates: false` and
  `"editable": false`.

## NetworkPolicy flow matrix

**Baseline: a real default-deny exists** — `default-deny` at `networkpolicy.yaml:19-27` selects
`podSelector: {}` with `policyTypes: [Ingress, Egress]` and no rules. **This is the single most
important thing in the file and it is correct**: the allow-rules that follow are additive on top of a
genuine deny, not decorative. 11 policies for 11 workloads, every required flow has both halves
(client egress + server ingress), and **I found no flow missing an allowance it needs today.** The
defects are all over-breadth plus one unimplementable future flow.

| Required flow | Policy | file:line | Verdict |
|---|---|---|---|
| default-deny baseline | `default-deny`, both policyTypes, no rules | :19-27 | **correct** — a real deny |
| DNS, all pods → kube-system:53 | `allow-dns` | :33-48 | correct (B-218: upstream recursion is an exfil channel) |
| sim → ingest:8443 only | `vehicle-sim` egress, TCP 8443, no other egress | :333-340 | **correct — tightest policy in the file**; §15 records it probe-tested (8443 connects, 5432/4222 time out) |
| sim → edge-1 NodePort:30443 (FABRIC) | egress → `ipBlock: NODE_CIDR`, TCP 30443 | `overlays/fabric/site.yaml:83-100` | correct — the only way to express a node-address hop; both halves kept so kind and FABRIC are diffable |
| device → ingest:8443 from outside | ingress ← `ipBlock: 0.0.0.0/0`, TCP 8443 | :62-71 | **correct by intent** — NodePort source IP is unknowable and is not what authenticates; the client cert is |
| ingest → nats:4222 | egress → nats | :77-83; server :130-139 | correct |
| processor → nats:4222 | egress → nats | :102-108; server :130-139 | correct — `consumer_info()` rides the 4222 client connection, so no 8222 grant needed |
| processor → timescaledb:5432 | egress → timescaledb | :111-116; server :164-181 | correct — and the designated break/fix allowance |
| fleet-api → timescaledb:5432 | egress → timescaledb | :253-259; server :164-181 | correct |
| grafana → timescaledb:5432 | egress → timescaledb | :212-218; server :164-181 | correct as a flow; the **credential** on it is superuser (B-201, B-211) |
| migrate → timescaledb:5432 | `db-clients`, matchExpressions `In [migrate, pg-backup]` | :296-314; server :164-181 | correct — selector values verified against the two pod labels |
| pg-backup → timescaledb:5432 | same | :296-314 | correct |
| **KEDA → nats:8222** | ingress ← `[namespaceSelector keda, podSelector {}]` | :143-149 | **correct but too broad** — the KEDA half works (real lag, so the file's silent-zero warning does not apply), but the two peers are a union (B-209, B-219) |
| browser → fleet-api:8081 via ingress | ingress ← ns `ingress-nginx` **or** `kube-system` | :236-244 | correct, and naming both rather than patching per-overlay is right (kind uses `ingress-nginx`, RKE2 `kube-system`). `ingress-nginx-nodeport.yaml:41-45` disables hostPort and does not enable hostNetwork, so the controller keeps a pod IP and the selector still matches — **the one thing that would silently break this** |
| any pod → fleet-api:8081 | ingress ← `podSelector: {}` | :245-252 | **too broad — live authz bypass** (B-208) |
| browser → grafana:3000 via ingress | ingress ← ingress-nginx / kube-system | :203-211 | correct at the network layer; the application behind it is B-201 |
| browser → web-ui:8080 via ingress | ingress ← ingress-nginx / kube-system | :273-282 | correct |
| web-ui → fleet-api | **none, deliberately** — `egress: []` | :283-292 | **correct — not a pod-to-pod flow.** The browser calls `/api` through ingress-nginx; `nginx.conf:1-12` states it does not proxy, and `app.js:24,80` fetches `/api/v1`. `egress: []` on a pod serving three static files is the right answer and the best-argued comment in the file |
| scrape 9100/9100/9101/9187 | four `podSelector: {}` ingress rules | :72-76, :97-101, :328-332, :182-185 | too broad for no benefit (B-207, B-220) |
| postgres-exporter → postgres | loopback inside the pod | `timescaledb.yaml:103-107` | correct by construction |
| Envoy → ingest-api | shared pod netns; API binds 127.0.0.1 | `ingest.yaml:140-141` | **correct by construction — §6.1's claim that this needs no NetworkPolicy holds, and it is the strongest structural control in the system** |
| kubelet → pod probes | not covered by any policy | — | works on kindnetd and Canal (neither filters host→pod by default). **Transfer risk only:** if Canal host endpoints are ever enabled, every `httpGet` probe fails at once and reads as a mass application fault |
| **ingest → timescaledb:5432** (denylist, §7.2) | **none** | ingest egress nats-only :77-83; tsdb ingress omits ingest :164-181 | **missing — blocks a documented control.** Not a defect today (the feature is unimplemented, B-203) but the first attempt will hang on a connect timeout that looks like a database fault |
| **fleet-api → Keycloak JWKS** (§6.6, P3) | **none** | fleet-api egress timescaledb-only :253-259 | missing — future. **The plan's remediation for the `FLEET_ALLOW_DEV_IDENTITY` accepted risk depends on a flow no policy permits and no Keycloak serves**; flipping the flag before adding both yields 401 on every request |

**Egress posture overall: genuinely restricted, and better than most.** `web-ui` has none,
`nats`/`timescaledb` declare `policyTypes: [Ingress]` only so `default-deny` denies their egress, and
no pod can reach the internet over TCP. The one universal hole is DNS (B-218). **No pod can reach the
database that should not** — the five permitted clients are processor, grafana, fleet-api, migrate and
pg-backup, and that list is exactly right.

## Observability gaps and cost

**Instrumented — well.** Thoughtful metric choices across all five services (`ingest_requests_total
{status}`, `ingest_readings_total`, `ingest_publish_seconds`; `processor_rows_written_total`,
`processor_batches_total{outcome}`, `processor_alerts_opened_total{kind}`,
`processor_batch_duration_seconds`, `processor_consumer_pending`, `processor_rollup_passes_total
{outcome}`; `sim_readings_sent_total`, `sim_readings_dropped_total{reason}`, `sim_posts_total{status}`,
`sim_buffer_readings`; `fleet_requests_total`, `fleet_query_seconds`). A postgres-exporter sidecar
runs. Envoy republishes both its own stats and the loopback-bound ingest-api `/metrics` on one target
with exact-path routes — **a genuinely elegant solution to the loopback-binding constraint.** Logs are
structured with `vehicle_id`/`batch_id`. Dashboards are provisioned from files, not clicks.

**Collected — nothing.** See B-207.
**Alerted — nothing.** Zero rules. Of the four §9 SLOs, **none** can currently be measured outside a
manual load test.
**Dashboards — one of four** (B-217).
**Three metrics are wrong even once collected** (B-216 + A2's A-124), which matters because they are
the ones the scaling evidence rests on.

### Cost of doing it properly

Assumptions beyond §8 (stated because §8 does not fix them): **scrape interval 30 s** → 87,552
samples/series/month, ~2 B/sample compressed; 3 log lines/batch at 400 B; series per component
(Python service ≈85 incl. `process_*`/`python_gc_*` defaults; Envoy sidecar ≈1,500; postgres-exporter
≈400; NATS exporter ≈300; platform ≈150/pod for cAdvisor+KSM and ≈1,300/node for node-exporter+kubelet).
**Sim pods counted only at 50 vehicles**, where Stage 3 really does run 50 of them; above that the
vehicles are real cars, not pods — which is why series count *falls* from 50 to 500. Rates: AMP
$0.90/10M samples (first 2B), $0.35/10M (next 250B), $0.03/GB-mo, $0.10/1B query samples; CloudWatch
Logs $0.50/GB; X-Ray $5.00/1M traces; Managed Grafana $9/editor, $5/viewer.

| | 50 veh | 500 veh | 5,000 veh | 50,000 veh |
|---|---|---|---|---|
| Pods / nodes | 61 / 5 | 17 / 6 | 77 / 20 | 512 / 160 |
| Active series | 23,860 | 18,528 | 76,678 | 562,190 |
| Samples/mo | 2.10 B | 1.62 B | 6.71 B | 49.2 B |
| AMP ingest | $184 | $146 | $345 | $1,833 |
| AMP storage + query | $2 | $1 | $4 | $23 |
| Log volume/mo | 79 GB | 788 GB | 7.9 TB | 78.8 TB |
| Logs (CloudWatch) | $42 | $418 | $3,940 | $39,400 |
| Logs (Loki on S3) | ~$40 | ~$120 | $763 | $12,590 |
| Traces (sample rate) | $33 (10%) | $33 (1%) | $33 (0.1%) | $33 (0.01%) |
| Managed Grafana | $52 | $77 | $170 | $590 |
| **Observability total** | **≈$313/mo** | **≈$675/mo** | **≈$1,315/mo** | **≈$2,880/mo** |
| Infra (B1 basis) | ≈$668 | ≈$855 | ≈$5,357 | ≈$42,985 |
| **Observability as % of infra** | **47%** | **79%** | 25% | 7% |

Worked arithmetic at the project's actual scale: series = 50 sims × 71 + 2 ingest × (85 + 1,500 Envoy)
+ 2 processor × 87 + 2 fleet-api × 108 + 400 + 300 + 400 + (61 × 150) + (5 × 1,300) = **23,860**.
Samples = 23,860 × 87,552 = **2.10 B**. AMP = (2,000M/10M × $0.90) + (101M/10M × $0.35) = **$183.54**.
Logs = 25 batches/s × 3 × 400 B = 30 KB/s = 78.8 GB × $0.50 = **$39.40**. Traces at 100% = 65.7M ×
$5/1M = $328; **at 10% head sampling, $33 — the single most important cost lever in the table, and not
mentioned anywhere in §9 or P5.**

**Two conclusions worth putting in the write-up.** First, observability cost here is **regressive**: it
is dominated by fixed per-node and per-pod platform series and by per-event log volume, so the small
deployment pays the highest relative price — at the project's own scale, watching the cluster costs
about as much as running it, and at 500 vehicles it costs more. Second, **managed services are the
wrong answer at this size.** Self-hosting Prometheus + Alertmanager in-cluster alongside the Grafana
already deployed costs, at 23,860 series with 15-day retention: 23,860 × 15 d × 2,880 scrapes/d × 2 B
≈ 2.1 GB of TSDB (a 20Gi PVC at $1.60/mo) plus ~0.5 vCPU / 2 GB of existing node capacity ≈ $15/mo —
**≈$17/month versus $313 managed, an 18× difference**, and it is the same software behind the same
Grafana. That is the recommendation: build B-207 in-cluster, sample traces at 10% from the start, and
replace per-batch log lines with counters before the log bill becomes the whole bill (already 61% of
observability spend at 500 vehicles and 91% at 50,000).

## Accepted-risk

| Item | Documented | Remediated | Verdict |
|---|---|---|---|
| Anonymous Grafana `Admin` | §9, §7; `grafana.yaml:53-57` | P3 | **ESCALATE → CRITICAL (B-201).** The framing assumes read-only dashboards behind a tunnel; the actual grant is Org Admin over a **superuser/table-owner** datasource — arbitrary SQL, a complete bypass of the `owner_id` predicate (§5.3: the owner role bypasses RLS), `DROP TABLE` on an unreplicated tier whose only recovery is an unrehearsed, unencrypted, unverified nightly dump (B-223), and `COPY ... FROM PROGRAM` for code execution. B-221 widens the reachable population from "anyone on the tunnel" to "any website the operator visits while the tunnel is open." **The remediation is also insufficiently scoped:** P3's Keycloak work fixes *authentication* and leaves the superuser datasource in place, so an authenticated `owner` would still get arbitrary SQL over the whole fleet. And a strictly cheaper fix exists today — the rubric's explicit escalation trigger. |
| `FLEET_ALLOW_DEV_IDENTITY=true` | §6.6, §11 P3 | P3 | **ESCALATE in combination.** Accepted on its own merits — clearly labelled, surfaced in the UI, flipping it 401s everything. But `settings.py:42` makes the fallback role **admin**, and `networkpolicy.yaml:245-252` lets every pod reach 8081, so together they are a live namespace-wide fleet read with **no header at all** (B-208). The accepted risk is "no real authentication yet"; the actual exposure is "no authorization boundary from inside the namespace." Delete the policy rule now — independent of P3. **Separately the P3 remediation is blocked by a gap nobody has noticed:** fleet-api has no egress to a Keycloak JWKS endpoint and no Keycloak is deployed. |
| `INGEST_ALLOW_INSECURE_IDENTITY` | §16, `.env.example` | P2 (Compose) | **Correctly accepted, and better than documented** — the Kubernetes default is already `false` in both the settings class and `ingest.yaml:147-148`, so the cluster is not exposed; only Compose is behind, which §16 states plainly. No escalation. |
| Single-replica data tier as deliberate SPOF | §10, §12 | by design; pg-backup from P4, restore drill P8 | Accepted, correctly, and stated up front. **One escalation note:** §10 says "a node loss on state-1 means restore from the pg-backup CronJob", and that CronJob currently produces an unencrypted dump on a local-path volume **on the same node**, with no offsite copy, no restore verification and no failure alert. A backup co-located with the thing it protects does not cover the failure mode the plan names it for. |
| Narrow `(metric, value)` rows | §5.2 | n/a | Accepted. No security or observability consequence. |
| Namespaced `Issuer` not `ClusterIssuer` | `certs.yaml:8-13` | not scheduled | Reasoning sound (dodges `--cluster-resource-namespace`), but the unstated cost is a **10-year RSA-4096 root CA key in the same namespace as all 11 workloads**, with no RBAC isolation and no rotation path (B-214). Not an escalation — latent, since nothing has `get secrets` — but it should be a recorded tradeoff, because it constrains every future RBAC grant in `fleet`. |
| Long-lived (90d) Envoy cert vs 24h device certs | `certs.yaml:60-71` | not scheduled | **ESCALATE → HIGH (B-202).** The reasoning is correct as far as it goes — Envoy does not hot-reload a `filename` source. It stops one step short: 90-day certs mean a *90-day* rollout, nothing performs it, and both probes are `tcpSocket` so the pod stays Ready through total handshake failure. **An accepted risk whose mitigation does not exist, not a tradeoff.** |

Per the inventory's instruction, the plan's own §G1-G7 table is not restated.

## Coverage

Primary slice read in full: `namespace.yaml`, `networkpolicy.yaml` (345 lines, all 11 policies),
`certs.yaml`, `fleet-overview.json` (parsed: 8 panels, 1 template variable, all `rawSql`, thresholds,
refresh, annotations), `dashboards.yml`, `timescaledb.yml`.

Cross-cutting security/observability fields across every workload manifest, both overlays, and
`deploy/kind/cluster.yaml`. **Verified by exhaustive grep that `runAsNonRoot`, `runAsUser`,
`seccompProfile`, `serviceAccountName`, `automountServiceAccountToken`, `imagePullPolicy`,
`imagePullSecrets`, `pod-security.kubernetes.io/*`, `privileged`, `hostNetwork`, `hostPID` and
`hostPath` appear nowhere in `deploy/`**, and that the 47-resource render contains **zero** RBAC
objects.

**Secret handling verified by reference only.** Delivery is `secretGenerator` from a gitignored
`secret.env` under kind, sealed-secrets on FABRIC (commented out so the overlay still builds), or
generated in-cluster by `fleetctl.py:961`. Three keys feed 14 `secretKeyRef`s and four `$(VAR)`-composed
DSNs, so the password is stored once — a sound design. **No hardcoded secret found.** I ran a pattern
scan over `deploy/`, `services/`, `libs/`, `db/`, `tools/`, `tests/`, `.github/`, `Makefile` and
`fc.sh` and classified all 29 hits **without printing any value**; the four that looked literal were
all false positives (`fleetctl.py:961` generates via `secrets.token_urlsafe(24)`; `:966` interpolates
that variable; `:825`/`:1108` read the RKE2 join token off the node at runtime; `ci.yml:114` uses
`${{ secrets.GITHUB_TOKEN }}`). I did **not** read `fabric_rc.txt`, `kubeconfig`, `secret.env`, or
anything under `tools/certs/out/` — only the `.example` variants, and only their key names.

**Could not assess.** (1) **trivy-based CVE scanning did not run** — every image judgement is a static
read of the tag and base image with **no vulnerability data**. Sizes/notes: `python:3.12-slim` ×4
(Debian 12, ~45 MB compressed, layer order correct — requirements before app code, so app edits do not
re-resolve dependencies), `nginx:1.27-alpine` (~20 MB), `envoyproxy/envoy:v1.32-latest` (~180 MB,
moving tag — B-212), `timescale/timescaledb:2.17.2-pg16` (~400 MB, reused as the migrate and backup
image — the right call, since `psql`/`pg_dump` must match the server), `nats:2.10-alpine` (~20 MB),
`grafana/grafana:11.4.0` (~400 MB), postgres-exporter (~25 MB). Startup impact is modest: the Python
images are cold-start dominated by uvicorn import (~1-2 s, consistent with the 3 s `initialDelaySeconds`)
and nothing compiles at runtime. **Grafana 11.4.0 (Nov 2024) and Envoy v1.32.x (Oct 2024) are both
roughly a year behind current — the window where unscanned CVEs matter most; a trivy pass on those two
should be the first thing run when the tool is available.** (2) NetworkPolicy enforcement verified only
by reading `deploy/kind/cluster.yaml:15-30`'s recorded probe result, so my "correct" verdicts are
policy-semantics verdicts, not live ones. (3) The FABRIC path is unexercised — the overlay renders but
`EDGE1_ADDR`/`NODE_CIDR` are placeholders only `fleetctl.py` can fill, so B-204's image-pull failure is
a reading of the manifests and CI config, not an observed one. (4) No kubeconform/kubeval, so no
offline API-schema check — in particular the `ScaledObject` and cert-manager CRD fields are unverified
against their schemas. (5) **Grafana's effective permission model was not tested live** — the B-201
chain is derived from the manifest env vars, the datasource role and Grafana's documented role
semantics; it should be confirmed on `kind` before the write-up quotes it, which is a
`curl -s localhost:30080/grafana/api/user` plus one `SELECT current_user` through Explore.
