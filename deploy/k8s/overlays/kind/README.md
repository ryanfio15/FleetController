# `deploy/k8s/overlays/kind/` — the local rehearsal target

The overlay for a local `kind` cluster (Kubernetes-in-Docker). This is where the
manifests get debugged before FABRIC is involved, and it is the overlay you will
use day to day.

Parent: [`deploy/k8s/overlays/README.md`](../README.md)

---

## Contents

| File | What it is | Committed? |
|---|---|---|
| `kustomization.yaml` | The overlay: the base, five image tags, and a Secret generator | Yes |
| `secret.env.example` | A template listing every key the Secret must contain | Yes |
| `secret.env` | The real credentials | **No — gitignored** |

---

## Quick start

```bash
cp deploy/k8s/overlays/kind/secret.env.example deploy/k8s/overlays/kind/secret.env
./fc.sh k8s-up        # cluster, dependencies, image build, load, apply
./fc.sh k8s-status
./fc.sh k8s-verify
```

Then open:

- **<http://localhost:30080/>** — the fleet grid
- **<http://localhost:30080/grafana/d/fc-fleet-overview>** — the dashboard
- Port **30443** is the device endpoint, mutual TLS only

The ports work because the cluster definition maps them from the host — see
[`deploy/kind/README.md`](../../../kind/README.md).

---

## What this overlay changes

Very little, which is the point.

### Image tags

All five service images are pinned to `dev`:

```yaml
images:
  - name: ghcr.io/ryanfio15/fleetcontroller/ingest-api
    newTag: dev
  # ... and the same for stream-processor, vehicle-sim, fleet-api, web-ui
```

`./fc.sh k8s-up` builds these locally and loads them straight into the cluster's
nodes, so nothing is pulled from a registry. The `dev` tag is reused on every
build.

> **A consequence worth knowing:** because `dev` is reused, a rebuilt image has
> the same tag as the one already on the node. `fc.sh` loads the new image
> explicitly rather than relying on a pull, so this works — but if you build an
> image outside `fc.sh`, remember to load it.

### The Secret

```yaml
secretGenerator:
  - name: fleet-db
    envs:
      - secret.env

generatorOptions:
  disableNameSuffixHash: false
```

Kustomize reads `secret.env` and generates a Secret named `fleet-db` with a
content hash appended to its name.

**`disableNameSuffixHash: false` is deliberate.** The hash means that changing a
password changes the Secret's name, which changes the pod specs that reference
it, which rolls the pods. Without it, you could rotate a password and have every
workload carry on using the old one until something unrelated restarted it —
with no indication that the rotation had not taken effect.

### Node placement: none

`kind`'s workers are interchangeable, so there is no `placement.yaml` here. The
FABRIC overlay pins workloads to tier-labelled nodes; this one lets the scheduler
decide.

### Storage class: the default

`kind` ships a default storage class that works. The FABRIC overlay has to patch
`local-path` onto the claims; this one does not.

---

## `secret.env` — the keys you need

`secret.env.example` lists them all:

| Key | What it is |
|---|---|
| `POSTGRES_USER` | Database superuser name |
| `POSTGRES_PASSWORD` | Superuser password |
| `POSTGRES_DB` | Database name |
| `FLEET_WRITER_PASSWORD` | Password for `fleet_writer`, the role the processor uses |
| `FLEET_API_PASSWORD` | Password for `fleet_api`, the role the read path uses |
| `GRAFANA_RO_PASSWORD` | Password for `grafana_ro` |

Note there is **no** `fleet_exporter` password. That role holds `pg_monitor` and
nothing else, and deliberately has no password — a test asserts it needs no
secret key.

A test also asserts that **every secret key a manifest reads is one an overlay
supplies**, so a manifest referencing a key that no overlay provides fails the
suite rather than producing a pod stuck in `CreateContainerConfigError`.

### The apply now checks this file first

`./fc.sh k8s-apply` reads `secret.env` and checks it for all six keys above
**before it applies or deletes anything in the cluster**. If a key is missing,
the command stops there. Nothing is applied, nothing is deleted, and the cluster
is left exactly as it was.

The error looks like this:

```
deploy/k8s/overlays/kind/secret.env: missing or empty required key(s): FLEET_API_PASSWORD GRAFANA_RO_PASSWORD

Copy the missing keys and fill in values from:
    deploy/k8s/overlays/kind/secret.env.example
```

Three things worth knowing about it:

- **It names every missing key at once.** You are not told about one key, asked
  to fix it, and then told about the next. One run, one complete list.
- **An empty value counts as missing.** `FLEET_API_PASSWORD=` is treated exactly
  the same as no line at all. So is a commented-out line such as
  `#FLEET_API_PASSWORD=...`. This catches the common case of someone commenting
  a key out while investigating something else and never putting it back.
- **It stops before any damage.** The apply normally deletes the old migration
  Job first, so a check that ran later would have already changed your cluster
  while refusing to finish the job.

If you searched for the phrase `missing or empty required key(s):` and landed
here, you are in the right place: copy the named lines from
`secret.env.example`, fill in your own values, and run `./fc.sh k8s-apply`
again.

### Keeping it out of git

`.gitignore` contains:

```
deploy/k8s/overlays/*/secret.env
!deploy/k8s/overlays/*/secret.env.example
```

The example is committed; the real file never is. If you add a key to the
Secret, add it to `secret.env.example` too — that file is how the next person
knows what is required.

---

## The `kind` cluster itself

Defined in [`deploy/kind/cluster.yaml`](../../../kind/README.md): one control
plane labelled `ingress-ready`, two workers, and host port mappings for 30443
and 30080.

| Command | What it does |
|---|---|
| `./fc.sh k8s-cluster` | Create the cluster |
| `./fc.sh k8s-deps` | Install cert-manager, the certificate CSI driver, KEDA and metrics-server |
| `./fc.sh k8s-up` | All of the above, plus build, load and apply |
| `./fc.sh k8s-down` | Delete the cluster |

`metrics-server` is installed only on this overlay. RKE2 on FABRIC ships it
already; `kind` does not, and without it the ingest autoscaler reports unknown
CPU and never scales.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `secret.env: no such file` | It is gitignored and must be created | `cp secret.env.example secret.env` |
| A pod is stuck in `CreateContainerConfigError`, with `Error: couldn't find key FLEET_WRITER_PASSWORD in Secret fleet/fleet-db-<hash>` | A Secret key a manifest expects is missing. This hits **four pods at once** — `fleet-api` (both replicas), `grafana` and `processor` — because each of them reads one of the three role passwords and Kubernetes will not start a pod whose environment refers to a key the Secret does not have. Knock-on symptoms follow and look unrelated: an empty Grafana dashboard, and NATS JetStream consumer lag climbing steadily (it reached 459 of 500 in the case this row is written from) because the processor never started. **The misleading part:** the `migrate` Job reported `Completed` throughout, so the one place you would look for an explanation said everything was fine | Add the three role passwords to `secret.env`, copying the lines from `secret.env.example`, then `./fc.sh k8s-apply`. Compare your `secret.env` against the example for anything else missing |
| `missing or empty required key(s): ...` when you run `./fc.sh k8s-apply` | The check described above found `secret.env` short of a key. This is the guard working: it ran before anything was applied or deleted, so your cluster is untouched | Copy the named keys from `secret.env.example`, fill in values, and run `./fc.sh k8s-apply` again |
| The `migrate` Job reports `Failed` rather than `Completed` | A role exists in the database but no password was supplied for it. **This is an improvement, not a regression** — the Job used to report `Completed` in this situation, which is what made the four broken pods above so hard to explain. Please do not "fix" it back | `kubectl -n fleet logs job/migrate`. The log names every role that is missing a password, the variable each one comes from, and what to do about it |
| A password rotation seems to have no effect | Rare here — the name hash forces a roll | Confirm `disableNameSuffixHash` is `false` |
| An image change has no effect | A rebuilt `dev` image was not loaded into the nodes | Use `./fc.sh k8s-up`, which loads it |
| The autoscaler shows unknown CPU | `metrics-server` is not installed | `./fc.sh k8s-deps` |
| Ports 30080 or 30443 are unreachable | The cluster was created without the port mappings | Recreate with `deploy/kind/cluster.yaml` |
| `kubectl apply -k` fails | The base reads files above the kustomize root | `./fc.sh k8s-apply` |
| An apply undoes `k8s-scale` | The overlay declares the replica count | Edit `replicas` in the base or overlay |
| The first apply after an upgrade is rejected by the admission webhook | A stale `ingress/grafana` survives | `k8s-apply` deletes it first |

---

## Related reading

- [`deploy/k8s/overlays/README.md`](../README.md) — both overlays compared
- [`deploy/k8s/README.md`](../../README.md) — the "things that will bite you" list
- [`deploy/kind/README.md`](../../../kind/README.md) — the cluster definition
- [`deploy/k8s/base/README.md`](../../base/README.md) — what this overlay builds on
- [`db/migrations/README.md`](../../../../db/migrations/README.md) — the roles these passwords belong to
