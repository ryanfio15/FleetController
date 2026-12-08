# `deploy/k8s/overlays/fabric/` — the five-node FABRIC overlay

Stage 3 of [the plan](../../../../docs/TECHNICAL_PLAN.md): RKE2 on five FABRIC
virtual machines, reached through an SSH bastion host.

> **You normally do not apply this overlay by hand.**
> [`deploy/fabric/fleetctl.py`](../../../fabric/README.md) provisions the slice,
> installs RKE2, and applies this overlay with the site's real values
> substituted in:
>
> ```bash
> python deploy/fabric/fleetctl.py up
> ```
>
> The rest of this page is what that script does on your behalf, and what to do
> when you want to drive a step yourself.

Parent: [`deploy/k8s/overlays/README.md`](../README.md)

---

## Contents

| File | What it is |
|---|---|
| `kustomization.yaml` | The overlay: the base, five `IMAGE_TAG` placeholders, two patch files, and three storage-class patches |
| `placement.yaml` | Pins every workload to a tier-labelled node |
| `site.yaml` | Substitutes the slice's real addresses into the certificate and the network policy |
| `ingress-nginx-nodeport.yaml` | Reconfigures the ingress controller RKE2 ships, from host ports to a NodePort |

---

## The two placeholders

`site.yaml` is a committed template containing two deliberately invalid values,
so that an unfilled one fails at `kubectl apply` **naming the field** rather
than deploying something subtly wrong.

| Placeholder | What it is | Where it is used |
|---|---|---|
| `EDGE1_ADDR` | edge-1's FABNetv4 address | `SIM_INGEST_URL`, and the ingest server certificate's subject alternative names — the simulators address ingest **by IP**, so the certificate must contain it or every handshake fails hostname verification |
| `NODE_CIDR` | The slice's FABNetv4 subnet, e.g. `10.132.4.0/24` | The `ipBlock` letting simulators reach edge-1's NodePort. That hop is **node-network** traffic, so no `podSelector` can describe it. |

`fleetctl.py` reads both back from the live slice. To check them by hand:

```bash
grep -n 'EDGE1_ADDR\|NODE_CIDR' site.yaml
```

### ⚠ The subject-alternative-name list is replaced, not merged

Kustomize **substitutes arrays rather than merging them**, so `site.yaml`
restates every name in the certificate's list in full. Anything added to the
base's list is silently dropped on FABRIC.

**Treat the two files as one list in two places.** If you add a name to
`deploy/k8s/base/certs.yaml`, add it here too.

### And a related limitation worth knowing

NodePort 30443 listens on **all five nodes**, so the platform offers a failover
path that the certificate forbids — only edge-1's address is in the certificate.
Recovering from the loss of edge-1 therefore means reissuing the certificate and
restarting every device. Fixing it properly means templating every node address
into `site.yaml`'s address list; `fleetctl.py` already discovers the subnet it
would need.

---

## Node placement

`placement.yaml` needs no editing, but it pins workloads to tiers that the RKE2
installation must have labelled. `fleetctl.py` writes them into each node's
`/etc/rancher/rke2/config.yaml` as `node-label`.

| Node | Label | Runs |
|---|---|---|
| cp-1 | `tier=control` | — (control plane only) |
| edge-1 | `tier=edge` | ingest |
| worker-1, worker-2 | `tier=pipeline` | processor, simulators, Grafana |
| state-1 | `tier=state` | NATS, TimescaleDB, migrate, pg-backup |

**A node that comes up without its label leaves pods `Pending` with no other
symptom**, which is why `up` prints the node list once the cluster forms:

```bash
kubectl get nodes -L tier     # confirm before applying
```

### Why the data tier is pinned, and what that costs

`local-path` volumes are **node-local**. The data tier therefore pins to state-1
and stays there — which makes **the data tier a single point of failure by
design**.

The redundancy story is JetStream replay plus the nightly backup CronJob, **not
replication**. That is a deliberate trade for a five-node research allocation,
and it is worth stating in any write-up rather than letting a reviewer discover
it.

Tests additionally assert that the backup does not run on the node it is the
backup *for*, and that the buffer does not share a node with the database it
buffers for — two placements that would quietly defeat the point of having
either.

---

## The database secret

`fleetctl.py` generates the passwords and creates the Secret directly, so they
never touch disk.

If you want the manifests reproducible from the repository alone — which is the
goal for this environment — use sealed secrets instead:

```bash
kubectl create secret generic fleet-db --dry-run=client -o yaml \
  --from-literal=POSTGRES_USER=fleet \
  --from-literal=POSTGRES_PASSWORD="$(openssl rand -base64 24)" \
  --from-literal=POSTGRES_DB=fleet \
| kubeseal --format yaml --namespace fleet > fleet-db-sealed.yaml
```

Then uncomment the `fleet-db-sealed.yaml` entry in `kustomization.yaml`.

A sealed secret is encrypted to **this cluster's own key**, so unlike
`secret.env` it is safe to commit — which is the whole point here, since FABRIC
is the environment that has to be reproducible from the repository alone.

**Generate a fresh password.** Do not reuse `.env`'s `devpassword`.

---

## Images

Images come from the GitHub Container Registry rather than being side-loaded:
`kind load docker-image` has no FABRIC equivalent, so the nodes **pull**, and
the images must be in the registry before the application is applied.

```bash
./fc.sh k8s-push        # builds all five and pushes them
```

They are pushed as `sha-<full-sha>` — the same tag the CI metadata action emits
for `type=sha,format=long`, so a local push and a CI push of the same commit
land on the same name. `kustomization.yaml` carries an `IMAGE_TAG` placeholder
that `fleetctl.py` substitutes with `sha-$(git rev-parse HEAD)`, exactly as it
does the address placeholders. Override with `up --image-tag <tag>`.

### ⚠ First deploy: make the five packages public

A brand-new registry package is **private by default**, and the FABRIC nodes
pull **anonymously** — there are no image pull secrets in these manifests.

Until you change the visibility, all five workloads sit in `ImagePullBackOff`
and `kubectl describe pod` reports a **401 authorization failure** against
`ghcr.io` — which reads like a mistyped tag rather than a permissions setting.

For each of `ingest-api`, `stream-processor`, `vehicle-sim`, `fleet-api` and
`web-ui`:

> **Packages → the package → Package settings → Danger Zone → Change visibility
> → Public**

`./fc.sh k8s-push` prints the five direct links. Confirm from a logged-out
shell:

```bash
docker manifest inspect ghcr.io/<you>/fleetcontroller/ingest-api:<tag>
```

### Forking

A fork must point the manifests at its own organisation. The `ghcr.io/ryanfio15`
path is hardcoded in all five base manifests and in both overlays' image blocks,
and `fc.sh`'s `IMAGE_PREFIX` does not reach them.

### If the nodes have no outbound internet

A separate and much rarer problem. The fallback is `docker save` → `scp` through
the bastion → `rke2 ctr images import` on each node.

---

## The ingress controller

`fleetctl.py` also applies `ingress-nginx-nodeport.yaml`, which reconfigures the
ingress controller RKE2 already ships — from host ports 80 and 443 to NodePort
30080.

That file targets `kube-system`, so it **cannot live inside this namespaced
overlay** and is applied separately.

---

## Why `fc.sh k8s-apply` refuses here

`./fc.sh k8s-apply` deliberately **refuses** when `K8S_OVERLAY=fabric`. It has
no way to fill the placeholders, and applying them stale is how you get a
cluster whose server certificate does not cover the address its devices dial.

```bash
python deploy/fabric/fleetctl.py up --only app    # the supported path
```

The **read-only** commands work fine against FABRIC with `KUBECONFIG` set:
`k8s-status`, `k8s-verify`, `k8s-psql`, `k8s-logs`, `k8s-scale`.

---

## Tunnels

FABRIC has no cloud load balancer, so external entry is a NodePort reached
through the bastion host.

**Each hop needs a different key** — FABRIC issues the bastion key and the
sliver key separately — and `ssh -i` sets one identity for the whole
invocation. So use a `ProxyCommand`, not `-J`, and give each hop its own `-i`:

```bash
# kubectl                                   (POSIX shells; see the note below)
ssh -i "<sliver-key>" -o "ProxyCommand=ssh -i '<bastion-key>' -W [%h]:%p '<bastion-user>@bastion.fabric-testbed.net'" -L 6443:localhost:6443 ubuntu@<cp-1>

# the ingress controller, for the browser
ssh -i "<sliver-key>" -o "ProxyCommand=ssh -i '<bastion-key>' -W [%h]:%p '<bastion-user>@bastion.fabric-testbed.net'" -L 30080:localhost:30080 ubuntu@<edge-1>
```

### The quoting is load-bearing and differs by platform

The inner `'...'` above is stripped by `/bin/sh -c` on POSIX systems. **Win32
OpenSSH runs the `ProxyCommand` through `cmd.exe`**, which passes `'` through to
the inner `ssh` — producing `Identity file '...' not accessible` and
`remote username contains invalid characters`.

On Windows the nested arguments go **unquoted**.
`python deploy/fabric/fleetctl.py tunnel` handles this for you.

### The easier route, on any platform

```bash
python deploy/fabric/fleetctl.py ssh-config
```

This verifies both keys and writes `Host fleet-cp-1` and `Host fleet-edge-1`
entries — with the port forwards and one identity file per hop — into the
credential bundle's SSH configuration. After that the two commands above become:

```bash
ssh -F <bundle>/.ssh/config -N fleet-cp-1
ssh -F <bundle>/.ssh/config -N fleet-edge-1
# or simply `ssh -N fleet-cp-1` if you ran ssh-config with --include
```

### Two details that waste time

- **`<cp-1>` and `<edge-1>` are *management* addresses, which on FABRIC are
  IPv6.** Hence `[%h]` — without the brackets the inner `ssh` reads the
  address's last group as a port number. `fleetctl.py tunnel` prints both
  filled in.
- **Offering the sliver key to the bastion** fails with
  `Permission denied (publickey,gssapi-keyex,gssapi-with-mic)` *before* the
  second hop is attempted — which reads like an unregistered or expired key
  rather than simply the wrong one of two.

### The kubeconfig

The file at `/etc/rancher/rke2/rke2.yaml` on cp-1 points at `127.0.0.1`, which
is exactly what a tunnel wants. Fetch it to `deploy/fabric/kubeconfig`, which is
gitignored.

---

## What is genuinely new here

Everything else was rehearsed on `kind`. What could not be:

- **Slice provisioning and the FABNetv4 network.**
- **Node labels and `nodeSelector` pinning actually mattering.** On `kind` the
  workers are interchangeable; here they are not.
- **`local-path` volumes being node-local** — which is why the data tier pins to
  state-1 and why it is a single point of failure by design.
- **Sealed secrets.**
- **The bastion tunnel**, and all the SSH quoting above.
- **Real inter-node latency.**

---

## Stage 3 exit criterion

Everything in
[the `kind` verification list](../../README.md#verification), through the
tunnel, plus:

```bash
# Drain a pipeline node — ingest stays up (PodDisruptionBudget)
kubectl drain worker-1 --ignore-daemonsets --delete-emptydir-data

# Kill the buffer — no data loss
kubectl -n fleet delete pod nats-0
```

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| All five workloads in `ImagePullBackOff` with a 401 from `ghcr.io` | The packages are private by default and nodes pull anonymously | Make all five public |
| Every device handshake fails hostname verification | `EDGE1_ADDR` is unfilled, or a name was added to the base certificate and not to `site.yaml` | The lists are replaced, not merged |
| Simulators cannot reach ingest | `NODE_CIDR` is unfilled; the node-network hop needs an `ipBlock` | Fill it from the live slice |
| Pods stay `Pending` with no other symptom | A node is missing its tier label | `kubectl get nodes -L tier` |
| A volume claim stays `Pending` | The `local-path` storage-class patch did not apply | All three claims need it |
| `./fc.sh k8s-apply` refuses | Deliberate — it cannot fill the placeholders | `fleetctl.py up --only app` |
| `Identity file '...' not accessible` on Windows | `cmd.exe` passed the quotes through | Use `fleetctl.py tunnel` or `ssh-config` |
| `Permission denied (publickey...)` before the second hop | The sliver key was offered to the bastion | One `-i` per hop |
| The inner `ssh` complains about a port | An IPv6 management address without `[%h]` | Add the brackets |
| A fork pulls from the wrong organisation | The registry path is hardcoded in the manifests | Edit all five base manifests and both overlays |

---

## Related reading

- [`deploy/fabric/README.md`](../../../fabric/README.md) — the provisioning script, credentials and the SSH quoting rationale
- [`deploy/k8s/overlays/README.md`](../README.md) — both overlays compared
- [`deploy/k8s/README.md`](../../README.md) — the verification list this extends
- [`deploy/k8s/base/README.md`](../../base/README.md) — what this overlay patches
