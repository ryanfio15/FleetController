# `deploy/k8s/base/` — every real manifest

The whole system as Kubernetes resources. The overlays on top of this change
only node placement, storage class, how the secret is supplied, and the site's
addresses — never application behaviour.

Parent: [`deploy/k8s/README.md`](../README.md) · Child:
[`prometheus/`](prometheus/README.md)

---

## Contents

| File | Resources it defines |
|---|---|
| `kustomization.yaml` | The resource list, the shared label, and the ConfigMap generators |
| `namespace.yaml` | The `fleet` Namespace, with Pod Security Standards enforced |
| `certs.yaml` | The certificate authority: a self-signed Issuer, the root Certificate, the signing Issuer, and Envoy's server Certificate |
| `nats.yaml` | The JetStream buffer as a StatefulSet, plus its ConfigMap |
| `timescaledb.yaml` | The database StatefulSet, a headless Service, and the metrics exporter |
| `migrate-job.yaml` | A Job running `db/migrate.sh` unmodified |
| `ingest.yaml` | **Two containers in one pod:** Envoy and ingest-api. NodePort, HorizontalPodAutoscaler, PodDisruptionBudget. |
| `processor.yaml` | The stream-processor Deployment and its KEDA ScaledObject |
| `vehicle-sim.yaml` | The simulated fleet as a StatefulSet, with per-pod certificates via a CSI volume |
| `fleet-api.yaml` | The read path Deployment and ClusterIP Service |
| `web-ui.yaml` | The static interface Deployment and Service |
| `grafana.yaml` | Grafana, provisioned from the generated ConfigMaps |
| `monitoring.yaml` | Prometheus: Deployment, Service, ServiceAccount, Role and RoleBinding |
| `ingress.yaml` | **One** Ingress, `fleet`, routing three backends |
| `pg-backup.yaml` | A nightly `pg_dump` CronJob and its storage claim |
| `networkpolicy.yaml` | Default-deny, plus one allowance per real traffic flow |
| [`prometheus/`](prometheus/README.md) | The scrape configuration and the alert rules |

---

## The eleven workloads

| Workload | Kind | Replicas | Scaling |
|---|---|---|---|
| `ingest` | Deployment | 2 | HorizontalPodAutoscaler, 2→4 on CPU |
| `processor` | Deployment | 1 | **KEDA**, 1→6 on buffer depth |
| `sim-car` | StatefulSet | 3 | Manual, up to 50 |
| `fleet-api` | Deployment | 1 | — |
| `web-ui` | Deployment | 1 | — |
| `grafana` | Deployment | 1 | — |
| `prometheus` | Deployment | 1 | — |
| `nats` | StatefulSet | 1 | — |
| `timescaledb` | StatefulSet | 1 | — |
| `migrate` | Job | — | Runs once |
| `pg-backup` | CronJob | — | Nightly |

---

## The ingest pod — two containers, one namespace

The most important manifest here, because the security model of the entire
device path is two facts about it:

1. **`ingest-api` binds `127.0.0.1`.** Envoy shares the pod's network namespace,
   so Envoy can reach the application and **nothing else in the cluster can.**
   "The API is only reachable via Envoy" is therefore a property of the network
   namespace, not a NetworkPolicy anyone has to maintain.
2. **Port 30443 is raw TCP through to Envoy.** Nothing terminates TLS in front
   of it, which is why ingest is a NodePort Service and explicitly *not* behind
   the ingress controller — a proxy in that path would strip the client
   certificate and the identity model would collapse silently.

### Details that will catch you out

| Detail | Why |
|---|---|
| `enableServiceLinks: false` | Kubernetes injects `SVCNAME_PORT` for every Service. The Service here is called `ingest`, so it injects `INGEST_PORT=tcp://10.96.x.x:8443` — exactly the variable the application reads its listen port from. uvicorn then exits with `Invalid value for '--port'` and the pod crash-loops while Envoy beside it stays happily ready. |
| `INGEST_PORT` set explicitly anyway | Belt and braces: an explicit entry beats an injected one even if someone removes the line above |
| `runAsUser` is **per container** | The two images have different non-root user IDs — 101 for Envoy, 10001 for the Python image. A single pod-level value would run one of them as an ID its filesystem does not belong to. |
| Envoy starts as 101, not root | The image's entrypoint already drops to `envoy`, but it does so *from root* — a root phase with full capabilities in the internet-facing TLS terminator. Starting at 101 takes the entrypoint's other branch and no root phase exists. |
| Envoy's image is pinned **by digest** | It was a floating `v1.32-latest` tag with `imagePullPolicy` unset, which defaults to `IfNotPresent` — the worst of both: not reproducible, and a node that cached the image never re-pulls, so a security fix never arrives |
| Probes are **TCP**, not HTTP | The admin interface is loopback-only, so there is no HTTP endpoint the kubelet can reach, and a TLS handshake from a probe would need a client certificate |
| ingest-api's probes are **`exec`** | The kubelet probes the pod IP; the application binds loopback. An HTTP probe fails forever and crash-loops a working pod. |
| No `readOnlyRootFilesystem` on Envoy | Its hot-restart path uses shared memory whose behaviour under a read-only root filesystem was not testable offline. Both mounted volumes are read-only. |
| ingest-api **does** get `readOnlyRootFilesystem` | It writes no files — its only outputs are standard output and the message buffer |

---

## Security posture

Every workload except the five deliberately deferred ones carries:

- `runAsNonRoot` with an explicit, image-matched user ID
- `allowPrivilegeEscalation: false`
- `capabilities: drop: ["ALL"]`
- `seccompProfile: RuntimeDefault`
- its **own** ServiceAccount with `automountServiceAccountToken: false`

The namespace enforces the restricted Pod Security Standard.

### Why a named ServiceAccount per workload

Every pod used to run as `default` with an automounted API token — a bearer
credential handed to a process that has no use for it, turning any
code-execution foothold into an authenticated API client.

Two settings are set, not one, and the duplication is deliberate: the pod spec's
`automountServiceAccountToken: false` is what actually stops the projection,
while the setting on the ServiceAccount keeps it off for any future pod that
names the account and forgets the pod-level line.

The point of a *named* account rather than merely turning the mount off is blast
radius later: the first time something genuinely needs to list pods, the grant
lands on that workload's account instead of on `default`, which every pod shares.

### The one pod that holds a token

**Prometheus**, on purpose — Kubernetes service discovery is how it finds what
to scrape. Its grant is a namespaced Role, one resource (`pods`), three read
verbs, and nowhere near `secrets`. A test asserts Prometheus is the **only**
token-bearing pod, because the moment a second one appears the grant stops being
scoped to the workload that was reviewed for it.

### The deliberately deferred workloads

| Workload | Why |
|---|---|
| `nats` | Owned by another review wave |
| `timescaledb` | Runs as user 0 **load-bearingly** — the image's entrypoint drops privileges itself. The one workload that genuinely needs restricted-standard review rather than a security context block. |
| `pg-backup` | Owned by another wave |
| `grafana` | Owned by another wave |
| `prometheus` | Hardened, but exempt from the no-token assertion for the reason above |

---

## Certificates

`certs.yaml` builds the chain in three steps:

```
fc-selfsigned (Issuer)  ──signs──>  fc-ca (Certificate, isCA, RSA-4096, 2 years)
                                          │ stored in Secret fc-ca-key-pair
                                          v
                                    fc-ca (Issuer)
                                          │
                        ┌─────────────────┴──────────────────┐
                        v                                    v
         ingest-server (Certificate, 90 d)      per-pod device certificates
         Secret: ingest-server-tls              issued at mount time by the
         mounted into Envoy                     certificate CSI driver, 24 h
```

### Two things to know

**The Issuers are namespaced, not cluster-scoped.** A ClusterIssuer reads its
keypair from cert-manager's own namespace, not from the namespace the
Certificate lives in — a mismatch that fails with a confusing "secret not found"
against a Secret you can plainly see.

**The root key lives in the application namespace.** `fc-ca-key-pair` is an
RSA-4096 private key sitting alongside all eleven workloads, and possession of
it mints a certificate for **any** vehicle. That is the whole trust story, and
it is tracked as a finding; the durable fix is a separate `fleet-pki` namespace,
which needs a cert-manager installation flag changed and so is not owned by this
file.

### ⚠ The renewal cliff

Envoy reads its certificate **once at config load** and never reloads it.
cert-manager rewrites `ingest-server-tls` at day 60, the kubelet updates the
file, and Envoy keeps serving the leaf it parsed at startup — so at **day 90
every device handshake fails**, with green pods, green TCP probes and no alert.

The same mechanism applies to the root at about 21 months. That is survivable
only because the 90-day cliff is seven times sooner and the fix — Envoy's secret
discovery service with a watched directory — removes both at once.

---

## Networking

`networkpolicy.yaml` is **default-deny**, then one allowance per real flow:

| From | To | Port |
|---|---|---|
| `vehicle-sim` | `ingest` | 8443 |
| `ingest` | `nats` | 4222 |
| `processor` | `nats`, `timescaledb` | 4222, 5432 |
| `fleet-api` | `timescaledb` | 5432 |
| `grafana` | `timescaledb`, `prometheus` | 5432, 9090 |
| `migrate`, `pg-backup` | `timescaledb` | 5432 |
| ingress namespaces | `fleet-api`, `web-ui`, `grafana` | — |

**`web-ui` has no egress at all.** It serves static files; a test confirms a
connection attempt from that pod to the database is blocked while the same
attempt from `fleet-api` succeeds.

> **NetworkPolicy filters only *new* connections.** Deleting an allowance does
> not sever established ones — conntrack keeps them — so the processor's
> connection pool goes on writing for as long as the pod lives. A break/fix test
> that only deletes a policy therefore proves nothing. **Restart the workload.**

---

## Ingress

**One** Ingress named `fleet`, three backends:

| Path | Service |
|---|---|
| `/` | `web-ui` |
| `/api` | `fleet-api` |
| `/grafana` | `grafana` |

`/auth` is reserved for Keycloak in Phase 3.

Two traps:

- **`/api` must not get a `rewrite-target` annotation.** `fleet-api` serves its
  routes under `/api/v1` itself, so the prefix is never stripped. Adding the
  annotation would `404` every route.
- **The first apply after the rename fails** on a cluster that ran the older
  manifests, because the stale `ingress/grafana` still exists and the admission
  webhook rejects the *whole* apply. `./fc.sh k8s-apply` deletes it first.

---

## The ConfigMap generators

`kustomization.yaml` generates ConfigMaps **directly** from the single copy of
each shared file:

| ConfigMap | Generated from |
|---|---|
| `migrations` | `db/migrations/*.sql` and `db/migrate.sh` |
| `envoy-config` | `deploy/envoy/envoy.yaml` |
| `grafana-datasources` | `deploy/grafana/provisioning/datasources/*.yml` |
| `grafana-dashboard-providers` | `deploy/grafana/provisioning/dashboards/dashboards.yml` |
| `grafana-dashboards` | `deploy/grafana/dashboards/*.json` |
| `prometheus-config` | `prometheus/prometheus.yml` and `prometheus/alerts.yml` |

This is why **`kubectl apply -k` does not work**: kustomize will not read above
its own root without `--load-restrictor LoadRestrictionsNone`, and `apply -k`
has no such flag. Use `./fc.sh k8s-apply`.

It is also why **adding a migration breaks the Job**: the generated ConfigMap's
name hash changes, and a Job's spec is immutable, so the apply fails with
`field is immutable`. `k8s-apply` deletes the Job first.

---

## Scaling

| Workload | Mechanism | Notes |
|---|---|---|
| `ingest` | HorizontalPodAutoscaler, 2→4 on CPU at 70% | A CPU *request* is mandatory — removing it silently disables autoscaling |
| `processor` | KEDA ScaledObject, 1→6 on buffer depth, `lagThreshold: 500` | **Never add a HorizontalPodAutoscaler.** KEDA creates and owns one; two autoscalers on one target flap. |
| `sim-car` | Manual | `./fc.sh k8s-scale N` — **reverted by the next apply**, because the overlay declares the count |

**Steady-state lag at 50 cars is about 40 pending, not 500**, so KEDA sits at
one replica. That is the system working. Demonstrating 1→6 needs a genuine
backlog — see [`deploy/k8s/README.md`](../README.md) for the procedure. Do not
tune the threshold down to the demonstration.

The processor has **no `hostPort` and must never get one**: the second replica
on a node would simply stay `Pending`.

---

## Changing a manifest

```bash
./fc.sh k8s-apply
./fc.sh k8s-status

python -m pytest tests/unit/test_k8s_security.py \
                 tests/unit/test_data_tier_placement.py \
                 tests/unit/test_monitoring.py -v
```

The tests render the manifests and assert the posture, so a new workload
**cannot arrive unhardened** — it must either carry the full security context or
be named explicitly as deferred, with a reason.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `kubectl apply -k` fails | Generators read above the kustomize root | `./fc.sh k8s-apply` |
| `field is immutable` on the Job | The migrations ConfigMap hash changed | Delete the Job first; `k8s-apply` does |
| The admission webhook rejects the whole apply | A stale `ingress/grafana` survives | Delete it; `k8s-apply` does |
| ingest crash-loops with `Invalid value for '--port'` | A Service link injected `INGEST_PORT` | `enableServiceLinks: false` |
| ingest-api probes fail forever | An HTTP probe against a loopback bind | Use `exec` probes |
| Every device handshake fails after 90 days | Envoy never reloaded the renewed certificate | Restart ingest; implement secret discovery |
| A NetworkPolicy change seems ineffective | Established connections survive | Restart the workload |
| `k8s-scale` is undone | The overlay declares the count | Edit `replicas` in the overlay |
| KEDA stays at one replica | Steady-state lag is far below the threshold. **Correct.** | Build a real backlog to demonstrate |
| A second processor replica stays `Pending` | A `hostPort` was added | Remove it |
| Autoscaling silently stops | A CPU request was removed | Restore it |
| cert-manager reports a missing Secret you can see | A ClusterIssuer reading the wrong namespace | Use namespaced Issuers |
| `The Job "migrate" is invalid: spec.template.spec.restartPolicy: Required value: valid values: "OnFailure", "Never"` | The Job's pod template has no `restartPolicy`. A Job requires `OnFailure` or `Never`; pod templates otherwise default to `Always`, which Jobs reject. | Restore `restartPolicy: OnFailure` in `migrate-job.yaml` |
| The processor logs `"database not ready, retrying"` and `/readyz` on fleet-api returns 503 `"database unavailable"` — and `kubectl -n fleet get job migrate` says `jobs.batch "migrate" not found` | The Job was rejected when you applied, so it never existed. `db/migrate.sh` never ran, so migration 004's roles still have no password. | Check `kubectl -n fleet get job migrate` **first**. Then re-apply and read the apply's exit code. |
| `./fc.sh k8s-apply` scrolls about 60 lines of `created` and `configured` and looks fine, but exited 1 | One object failed validation part-way through. Its error scrolls past among the successes. | Check the exit code with `echo $?`, then re-run through `--dry-run=server` to see only the rejection |

### How the three rows above are caught now

The missing `restartPolicy` is caught by the tests. `tests/unit/test_k8s_security.py`
renders every manifest and asserts that **every** Job and CronJob pod template
sets `restartPolicy` to `OnFailure` or `Never`, so dropping it again fails in
continuous integration (CI) instead of at apply time on a real cluster. The
stronger check — handing the render to the API server itself — is deliberately
**not** in the automated tests, because it needs a cluster to talk to and CI has
none. It is still worth one minute by hand before a real apply:

```bash
kubectl kustomize --load-restrictor LoadRestrictionsNone deploy/k8s/overlays/kind \
  | kubectl apply --dry-run=server -f -
```

Correct output for the Job is the line `job.batch/migrate created (server dry
run)`. `--dry-run=server` validates and discards: it changes nothing in the
cluster. Swap `kind` for `fabric` to check the other overlay.

---

## Related reading

- [`deploy/k8s/README.md`](../README.md) — the full "things that will bite you" list and the verification record
- [`prometheus/README.md`](prometheus/README.md) — scrape configuration and alert rules
- [`deploy/k8s/overlays/README.md`](../overlays/README.md) — what the two clusters change
- [`deploy/envoy/README.md`](../../envoy/README.md) — the sidecar configuration
- [`db/README.md`](../../../db/README.md) — what the migrate Job runs
- [`tests/README.md`](../../../tests/README.md) — the manifest tests
