# `deploy/k8s/` — the Kubernetes manifests

Stage 2 of [the plan](../../docs/TECHNICAL_PLAN.md): the full architecture
expressed as **kustomize** — a base holding every real manifest, plus two thin
overlays for the two clusters this runs on.

If you read only one section of this page, read
[Things that will bite you](#things-that-will-bite-you). Every item in it fails
*confusingly* rather than obviously, and most of them cost somebody an afternoon.

Parent: [`deploy/README.md`](../README.md) · Children:
[`base/`](base/README.md) · [`overlays/`](overlays/README.md)

---

## Layout

```
base/                  every real manifest — all eleven workloads
overlays/kind/         the local rehearsal target: no node tiers, generated secret
overlays/fabric/       RKE2 on five FABRIC virtual machines: tier pinning, sealed secrets
```

### The rule about overlays

> **If an overlay ever has to patch application *behaviour*, that is a bug in
> the base.** Push the difference into an environment variable instead.

Today the overlays differ only in:

- node placement,
- storage class,
- how the secret is supplied,
- and the site's own addresses.

Never in what the application does.

---

## Quick start on `kind`

Requires `kind`, `helm`, `kubectl` and Docker.

```bash
cp overlays/kind/secret.env.example overlays/kind/secret.env
cd ../.. && ./fc.sh k8s-up      # cluster, dependencies, image build, load, apply
./fc.sh k8s-status              # watch it come up
./fc.sh k8s-verify              # the Stage 0 exit criterion, on-cluster
```

Then open:

- **<http://localhost:30080/>** — the fleet grid
- **<http://localhost:30080/grafana/d/fc-fleet-overview>** — the dashboard

---

## What is deployed, and what is not

| Component | Present | Notes |
|---|---|---|
| ingest (Envoy + ingest-api), 2→4 on CPU | yes | NodePort 30443, raw TCP passthrough to Envoy |
| NATS with JetStream, 1 | yes | The stream is declared by ingest at startup, not by a manifest |
| stream-processor, 1→6 via KEDA | yes | The scaling demonstration target |
| TimescaleDB + the Postgres exporter, 1 | yes | 20 GiB claim, headless Service |
| Grafana | yes | Provisioned from [`deploy/grafana/`](../grafana/README.md) |
| vehicle-sim, 3→50 | yes | StatefulSet, one certificate per pod |
| Migrations | yes | Runs `db/migrate.sh` **unmodified** |
| Nightly backup | yes | `pg_dump -Fc`, 7-day retention |
| fleet-api | yes | ClusterIP behind the ingress at `/api`; scope enforced in SQL |
| web-ui | yes | Static nginx at `/`, with Grafana embedded |
| Prometheus + alert rules | yes | See [`base/prometheus/`](base/prometheus/README.md) |
| Keycloak and device provisioning | **no** | Phase 3. `ingress.yaml` reserves `/auth`; `FLEET_ALLOW_DEV_IDENTITY` stands in. |

---

## Things that will bite you

Each of these is commented at the point in the manifests where it matters.
They are collected here because this is where people look *second*.

### `kubectl apply -k` will not work

The `configMapGenerator`s read `db/`, `deploy/envoy/` and `deploy/grafana/`
directly, so there is exactly one copy of every shared file. Kustomize refuses
to read above its own root without
`--load-restrictor LoadRestrictionsNone`, and `apply -k` has no such flag.

**Use `./fc.sh k8s-apply`**, which renders and pipes to `apply -f -`.

### The migrate Job must be deleted before re-applying

A Job's spec is immutable. Adding a migration changes the ConfigMap's name hash,
and the apply then fails with `field is immutable`. `k8s-apply` handles the
deletion for you.

### The first apply after the Ingress was renamed fails

The Ingress used to live at the bottom of `grafana.yaml` as `ingress/grafana`.
It is now `ingress.yaml` as `ingress/fleet`, routing three backends.

`kubectl apply` prunes nothing, so on a cluster that ran the older manifests
both exist at apply time — and the ingress admission webhook rejects the
**whole apply**:

```
admission webhook "validate.nginx.ingress.kubernetes.io" denied the request:
host "_" and path "/grafana" is already defined in ingress fleet/grafana
```

The error names no stale resource, and the apply it blocks is the one that would
have replaced it. Both `./fc.sh k8s-apply` and `fleetctl.py` delete the stale
Ingress first.

### `/api` must not get a `rewrite-target` annotation

`fleet-api` serves its routes under `/api/v1` itself, so the prefix is never
stripped. Adding the annotation that usually accompanies a path prefix would
`404` every route.

### web-ui's nginx must not proxy to fleet-api in the cluster

The ingress controller routes `/api`. A second proxy inside the pod would be a
path around the NetworkPolicy.

Under Compose there *is* no ingress controller, so
[`deploy/compose/web-ui-gateway.conf`](../compose/README.md) bind-mounts a
configuration that *does* proxy. That file is the single place the two
environments differ in routing, and `ingress.yaml` is the source of truth it
follows.

### ingest-api's probes are `exec`, not `httpGet`

It binds `127.0.0.1` on purpose — that is what makes "reachable only via Envoy"
structural rather than a convention. The kubelet probes the **pod IP**, so an
HTTP probe would fail forever and crash-loop a perfectly healthy pod.

### Nothing may terminate TLS in front of port 30443

Ingest is a NodePort Service straight through to Envoy, and deliberately **not**
behind the ingress controller. A proxy in that path strips the client
certificate, and the identity model then fails open-ish and silently.

### The processor has no `hostPort`, and must never get one

Stage 0 found that a fixed host port blocks replica scaling. `hostPort` is the
same mistake in Kubernetes: the second replica on a node simply stays `Pending`.

### Never add a HorizontalPodAutoscaler to the processor

KEDA creates and owns one. Two autoscalers on one target flap against each
other.

### NetworkPolicy only filters *new* connections

Deleting an allowance does **not** sever established connections — conntrack
keeps them, so the processor's connection pool goes on writing happily for as
long as the pod lives.

A break/fix test that only deletes a policy therefore "proves" enforcement works
when **nothing was tested**. Restart the workload after changing a policy.

### `k8s-apply` reverts `k8s-scale`

The overlay declares the simulator's replica count, so an apply scales the fleet
back to it. For a fleet size that survives, edit `replicas` in the overlay —
that is where "the fleet grows by changing one number" actually lives.

### `k8s-apply` refuses to run against a cluster that is not `kind`

`./fc.sh k8s-apply` reads `kubectl config current-context` before it touches
anything. With `K8S_OVERLAY` at its default of `kind`, a context whose name does
not begin with `kind-` is refused, with **exit code 2**, before any change is
made to any cluster.

**Why.** The kind overlay was once applied to the live five-node FABRIC cluster.
`K8S_OVERLAY` defaults to `kind`, while `KUBECONFIG` can point anywhere, and on
that day it pointed at FABRIC. **The apply succeeded and exited 0** — which is
what made it expensive, because nothing warned anybody.

The kind overlay has no `placement.yaml`, so every `nodeSelector` was stripped
and the workloads scattered: the stream processor onto the control-plane node,
ingest off the edge tier. The kind overlay also generates its own database
Secret, so the database roles' passwords diverged from the Secret the clients
were reading, and the pods logged:

```
FATAL: password authentication failed for user "fleet_writer"
```

The pipeline was down for **22 hours**, with **119,000 messages** backed up in
the NATS JetStream buffer — the message buffer that sits between ingest and the
stream processor.

**What you see now.** The refusal names the context it found and gives both ways
forward:

```bash
# if you meant the local kind cluster
kubectl config get-contexts
kubectl config use-context kind-fleet

# if you meant FABRIC
python deploy/fabric/fleetctl.py up --only app
```

**The escape hatch.** There is one, for exactly one situation: a genuine kind
cluster whose context was **renamed**, so that a rename is not a dead end.

```bash
FC_ALLOW_FOREIGN_CONTEXT=1 ./fc.sh k8s-apply
```

It is **not** a way to overrule the check. It still prints a warning naming the
context it is proceeding against, so the override appears in your output instead
of hiding in your shell profile.

| Name | Default | What it means | What changes if you set it |
|---|---|---|---|
| `FC_ALLOW_FOREIGN_CONTEXT` | unset | The exact value `1` skips the context check. No other value does anything — `true`, `yes` and `0` all leave the guard in place | You can apply the kind overlay to any cluster, including FABRIC. The guard will only warn, naming the context, instead of refusing. Use it for a renamed kind cluster and nothing else |

**One honest limitation.** The check reads the context *name*, not the cluster.
So it also refuses any other non-kind cluster — a managed cluster, a remote dev
cluster. **That is intended:** the kind overlay's generated Secret and its
missing `placement.yaml` are wrong for every cluster that is not the local kind
one, not only for FABRIC. And it cannot tell a renamed kind cluster from a
production one, which is precisely why the override exists and why it warns.

The fabric overlay never reaches this check — `k8s-apply` already refuses that
overlay outright, for a different reason. Both refusals are explained together
in [`overlays/fabric/README.md`](overlays/fabric/README.md).

This behaviour is covered by tests in `tests/unit/test_fc_sh.py`: the refusal,
the silence on success, the override, the fact that only `1` opens it, and the
guard's position in the `k8s-apply` sequence — it runs before the first command
that changes the cluster. So it is checked, not folklore.

### Steady-state lag at 50 cars is about 40 pending, not 500

The processor is comfortably faster than the fleet, so KEDA's
`lagThreshold: 500` never fires at steady state and it sits at one replica.
**That is the system working**, not a misconfiguration.

It does mean the 1→6 scaling claim can only be demonstrated against a genuine
backlog, as below. **Do not "fix" it by tuning the threshold down to the demo.**

### cert-manager Issuers here are namespaced, not ClusterIssuers

A ClusterIssuer reads its certificate-authority keypair from cert-manager's own
namespace, not from `fleet`, and the mismatch reports a missing Secret that you
can plainly see in the namespace you are looking at.

### Envoy does not reload its certificate

Envoy reads its certificate as a file **once at config load**. cert-manager
rewrites the Secret at day 60 and the kubelet updates the file, but Envoy keeps
serving the certificate it parsed at startup — so at **day 90 every device TLS
handshake fails**.

Both ingest probes are TCP probes on 8443, which succeed at the TCP accept
*before* the handshake. The symptom is therefore a green pod, green probes,
`restartCount: 0`, no alert, and a fleet that buffers and then drops. This is
tracked; the fix is Envoy's secret-discovery service with a watched directory.

---

## Verification

All of the following were run on `kind` (Kubernetes v1.37) and passed, beyond
`k8s-verify` itself.

| Claim | Result |
|---|---|
| End-to-end through mutual TLS and NodePort | 1,740 readings/min, 3 cars, **2.2 s behind** — inside the 5 s target |
| The contract matrix, on-cluster | `202`, `403` (Common Name ≠ body), `413` (501 readings), `400` (out of range) all correct |
| No client certificate | Fails at the **TLS handshake**, not with an HTTP status |
| A bad reading rejects the whole batch | **Zero** rows written for the `400` |
| Per-pod certificates | 50 pods, 50 distinct Common Names, each equal to its pod name |
| KEDA 1→6 under a real backlog | Scaled **1 → 3 → 4 → 5 → 6**, drained about 600,000 messages to zero lag in roughly 60 s |
| No duplicates at 6 replicas | **0 duplicate groups** across 246,982 rows from 50 vehicles |
| NetworkPolicy genuinely enforced | The allowed path connects; denied paths time out |
| Grafana through the ingress on :30080 | HTTP 200, `database: ok` |
| web-ui and fleet-api on FABRIC :30080 | `/`, `/app.js`, `/api/v1/summary`, `/grafana/api/health` all 200 |
| One Ingress, three backends | `ingress/fleet` only; `/`, `/api` and `/grafana` each reach their own Service |
| The authorisation rule, on-cluster | `owner` A → `sim-car-1` **200**, `sim-car-0` **404**, `admin` → **200** |
| Series downsampling | 1,800 points at 2 s buckets over a 1 h window |
| web-ui has no egress | `nc -z timescaledb 5432` from the UI pod **blocked**; from fleet-api, allowed |

### The commands

```bash
# Negative mutual-TLS cases. These must fail at the HANDSHAKE, not merely
# return a non-200 status.
curl -sv https://localhost:30443/v1/telemetry                     # no certificate
curl -sv --cert foreign.crt --key foreign.key \
        https://localhost:30443/v1/telemetry                      # wrong authority

# A valid certificate with a mismatched body gives 403 — the body's vehicle_id
# is never trusted. 501 readings gives 413. One reading at coolant_temp=9999
# gives 400, with zero rows written.

# KEDA 1 -> 6. Steady state will NOT do it (lag sits near 40), so this blocks
# the processor's path to the database to build a genuine backlog.
#
# Note the restart: without it the existing connection pool survives the policy
# change and nothing happens at all.
./fc.sh k8s-scale 50
kubectl -n fleet delete networkpolicy processor
kubectl -n fleet rollout restart deploy/processor
kubectl -n fleet get hpa keda-hpa-processor -w     # lag passes 500, replicas 1->6

./fc.sh k8s-apply                                  # policy restored, lag drains to 0

# The no-duplicates claim, now at six replicas draining a backlog
./fc.sh k8s-psql -c "SELECT count(*) FROM (SELECT vehicle_id, metric, ts FROM \
  readings GROUP BY 1,2,3 HAVING count(*) > 1) d;"

# That same sequence doubles as the NetworkPolicy break/fix test and the chaos
# case "kill the database path": lag grows, nothing is lost, and the backlog
# drains on recovery.

# Pod disruption budget: drain a node, ingest stays up
kubectl drain fleet-worker --ignore-daemonsets --delete-emptydir-data
```

---

## Everyday commands

| Command | What it does |
|---|---|
| `./fc.sh k8s-up` | Everything: cluster, dependencies, build, load, apply |
| `./fc.sh k8s-apply` | Re-render and apply the manifests, handling the Job and Ingress quirks. **Refuses with exit 2 if your kubectl context is not a `kind-*` one**, so the laptop overlay cannot reach a real cluster |
| `./fc.sh k8s-status` | Watch the workloads come up |
| `./fc.sh k8s-verify` | The exit criterion, through mutual TLS and the NodePort |
| `./fc.sh k8s-scale N` | Scale the simulated fleet — **reverted by the next apply** |
| `./fc.sh k8s-logs SVC` | Tail one workload |
| `./fc.sh k8s-psql` | Database shell in-cluster |
| `./fc.sh k8s-push` | Push images for the FABRIC path |
| `./fc.sh k8s-down` | Delete the cluster |

---

## Related reading

- [`base/README.md`](base/README.md) — every manifest, workload by workload
- [`base/prometheus/README.md`](base/prometheus/README.md) — scrape configuration and alert rules
- [`overlays/README.md`](overlays/README.md) — how the two clusters differ
- [`overlays/kind/README.md`](overlays/kind/README.md) — the local target
- [`overlays/fabric/README.md`](overlays/fabric/README.md) — the five-node target
- [`../kind/README.md`](../kind/README.md) — the cluster definition itself
- [`../envoy/README.md`](../envoy/README.md) — the sidecar configuration
- [`../fabric/README.md`](../fabric/README.md) — provisioning the real cluster
