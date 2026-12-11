# `deploy/` — every way of running FleetController

This directory holds all the deployment configuration. There are three ways to
run the system, and they are deliberately staged: each one is debugged before
the next is attempted.

Parent: [repository README](../README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../docs/TECHNICAL_PLAN.md) §3

---

## The three environments

| Environment | What it is | When you use it |
|---|---|---|
| **Docker Compose** | The whole stack on one machine | Daily development. Fastest loop. |
| **`kind`** | Kubernetes-in-Docker, a single-node cluster locally | Debugging the Kubernetes manifests before a real cluster is involved |
| **FABRIC** | A five-node RKE2 cluster on a national research testbed | The real deployment |

The staging is the point. Debugging a manifest on a remote multi-node cluster
with a 30-minute provisioning cycle is miserable; debugging it on `kind` takes
seconds. By the time the manifests reach FABRIC, the only new variables are the
ones FABRIC actually introduces — node placement, real addresses, real network
topology.

---

## Contents

| Directory | What it configures |
|---|---|
| [`compose/`](compose/README.md) | The Docker Compose stack, plus the nginx gateway that fronts it |
| [`envoy/`](envoy/README.md) | The mutual-TLS proxy. **One copy**, used by both Compose and Kubernetes. |
| [`grafana/`](grafana/README.md) | Dashboards and data sources, provisioned from files |
| [`k8s/`](k8s/README.md) | Kustomize base and the two overlays |
| [`kind/`](kind/README.md) | The local cluster definition |
| [`fabric/`](fabric/README.md) | One Python script that provisions the FABRIC slice and deploys to it |

---

## The rule that keeps the environments honest

> **One copy of anything load-bearing.**

The Envoy configuration, the database migrations and the Grafana provisioning
each exist **once**. Kubernetes mounts them as ConfigMaps generated directly
from these directories; Compose bind-mounts the same files. There is no
"Kubernetes version" of the Envoy config to drift from the Compose one.

This has a practical consequence worth knowing about, covered in
[`k8s/README.md`](k8s/README.md): because the kustomize generators read files
*above* their own root, plain `kubectl apply -k` does not work. Use
`./fc.sh k8s-apply`.

### And the matching rule for overlays

> **If an overlay ever has to patch application *behaviour*, that is a bug in
> the base.**

Push the difference into an environment variable instead. Today the two overlays
differ only in node placement, storage class, how the secret is supplied, and
the site's own addresses — never in what the application does.

---

## How the environments actually differ

This table is the honest summary. The differences are deliberate, and each one
is a Stage 0 limitation that the Kubernetes path closes.

| | Compose | Kubernetes |
|---|---|---|
| Transport to ingest | **Plain HTTP** | HTTPS with mutual TLS through Envoy |
| Vehicle identity | Claimed from a shared volume with a lease | A per-pod certificate, Common Name equals pod name |
| Ingest's bind address | `0.0.0.0` — no sidecar exists | `127.0.0.1` — reachable only through Envoy |
| Identity trust | `INGEST_ALLOW_INSECURE_IDENTITY=true` | `false` |
| Routing | An nginx gateway container proxies `/` and `/api` | An ingress controller routes three backends |
| Network isolation | None — anything on the Docker network can reach anything | NetworkPolicies, default deny |
| Secrets | `.env` | A generated or sealed Secret |
| Scaling | `./fc.sh scale N` manually | A HorizontalPodAutoscaler for ingest, KEDA for the processor |
| Database credentials | Superuser | Least-privilege roles per service |

**The Compose path's lack of transport security is the single largest known
limitation of Stage 0.** Anything on the Docker network can forge the header
that carries client-certificate identity. That is closed by the Envoy sidecar in
the Kubernetes path.

---

## Getting started with each

### Docker Compose

```bash
./fc.sh up
./fc.sh verify
# open http://localhost:8088/
```

Only Docker Desktop is needed. See [`compose/README.md`](compose/README.md).

### `kind`

```bash
cp deploy/k8s/overlays/kind/secret.env.example deploy/k8s/overlays/kind/secret.env
./fc.sh k8s-up
./fc.sh k8s-verify
# open http://localhost:30080/
```

Needs `kind`, `helm`, `kubectl` and Docker. See
[`k8s/README.md`](k8s/README.md) — in particular its "things that will bite you"
section, which is the most useful page in this directory.

### FABRIC

```bash
python deploy/fabric/fleetctl.py check    # read-only, creates nothing
python deploy/fabric/fleetctl.py up
```

Needs FABRIC credentials. Always start with `check`. See
[`fabric/README.md`](fabric/README.md).

---

## Gotchas that span environments

| Symptom | Cause | Fix |
|---|---|---|
| `kubectl apply -k` fails with a load-restriction error | The generators read files above the kustomize root, which `apply -k` cannot permit | Use `./fc.sh k8s-apply` |
| An Envoy change works in one environment and not the other | It should not — there is one config file. Check the mount, not the file | See [`envoy/README.md`](envoy/README.md) |
| A dashboard appears locally but not in the cluster | The ConfigMap was not regenerated | Re-run `./fc.sh k8s-apply` |
| Something works on Compose and fails on Kubernetes | Usually the transport or identity difference in the table above | Check `INGEST_ALLOW_INSECURE_IDENTITY` and whether certificates are present |
| A NetworkPolicy change appears to have no effect | Policies filter **new** connections only; established ones survive in conntrack | Restart the workload after changing a policy |
| `./fc.sh k8s-apply` undoes `./fc.sh k8s-scale` | The overlay declares the replica count | Edit `replicas` in the overlay for a durable change |
| `missing or empty required key(s): ...` from either `./fc.sh up` or `./fc.sh k8s-apply` | One check, two files. Each environment keeps its database credentials in its own file, and the command refuses to run when that file is short of a key — before anything is built, applied or deleted. Compose reads `.env`; the cluster reads `deploy/k8s/overlays/kind/secret.env`. The error always names the file it read and every key it could not find | Copy the named lines from that file's example sibling — `.env` from `.env.example`, `secret.env` from `secret.env.example` — and run the command again. An empty value and a commented-out line both count as missing |
| A database key is required in one environment and **absent from the other, on purpose** | `.env` needs five database keys; `secret.env` needs six. The extra one is `FLEET_API_PASSWORD`. In the cluster, the fleet API connects as the restricted `fleet_api` database role and needs that role's password. Under Compose it connects as the database superuser instead, so the key would be unused. This is a genuine, deliberate difference — not a key someone forgot to copy across | Nothing to fix. Do not add `FLEET_API_PASSWORD` to `.env` expecting it to help: nothing under Compose reads it. If you ever do want both environments to match, it takes four coordinated edits, listed in the comment block in `.env.example` |
| The migration refuses to report success, saying a role has no password | In both environments, the migration sets a password on each least-privilege database role. If a role exists and no password was supplied for it, the migration now fails instead of quietly carrying on. Under Compose that also stops the processor and the fleet API from starting, because both wait for the migration to complete successfully | Read the explanation where the migration ran: `./fc.sh logs migrate` under Compose, or `kubectl -n fleet logs job/migrate` in the cluster. It names each affected role, the variable its password comes from, and the file to put it in |

---

## Related reading

- [`docs/TECHNICAL_PLAN.md`](../docs/TECHNICAL_PLAN.md) §3 — why this staging
- [`services/README.md`](../services/README.md) — what is being deployed
- [`db/README.md`](../db/README.md) — the migration path shared by all three
- [`tests/README.md`](../tests/README.md) — the manifests are tested; see `test_k8s_security.py`
