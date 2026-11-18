# review/00-inventory.md — Phase 0 inventory & baseline

Generated for the `review/full-audit` pass. **Every review agent receives this file
plus `docs/TECHNICAL_PLAN.md` (836 lines, the authoritative design doc).**

Branch: `review/full-audit`, forked from `main` @ `ccd8f58` (tree was clean).

---

## 1. Architecture

FleetController is a fleet-telemetry pipeline: streaming OBD-II readings, trip logs,
and alerts for overheating, trouble codes and weak batteries.

```
vehicle-sim ──mTLS──> [Envoy sidecar] ──> ingest-api ──> NATS JetStream
  (×3→50)                                  202/400/403/      durable buffer
                                           413/503           (FILE, 4GiB, 24h)
                                                                   │
                                                                   v
                                                          stream-processor
                                                       (pull consumer, 1→6 KEDA)
                                                                   │
                                                                   v
                                                            TimescaleDB
                                                         (hypertable + SQL rollups)
                                                             │          │
                                                             v          v
                                                        fleet-api    Grafana
                                                             │          │
                                                             └──> web-ui (browser)
```

Key invariants the review must not break:

- **Effectively-once storage.** Processor acks a JetStream message only after its
  rows commit; the `readings_pk` unique index absorbs redeliveries.
  (`stream-processor/app/main.py:8-11`, `db/migrations/001_init.sql:41`)
- **Stateless processor.** Trips and sustained-condition alerts are derived in SQL
  (`rollup.py`) precisely because up to 6 replicas share one consumer with no
  per-vehicle ordering. (plan §6.3)
- **Authorization lives in SQL.** Every vehicle-touching statement carries
  `(%(whole_fleet)s OR v.owner_id = %(user_id)s::uuid)`. Hand-rolled stand-in for
  RLS. (`fleet-api/app/queries.py:6-20`)
- **No environment branching.** Compose and Kubernetes differ only in environment
  variables; there is no `if RUNNING_IN_K8S` anywhere. (plan §4 rule 2)
- **Data tier is a deliberate single point of failure.** (`deploy/k8s/base/nats.yaml:5`)

## 2. Components

| Component | Language / image | Replicas (k8s) | Notes |
|---|---|---|---|
| `vehicle-sim` | Python 3.12 | 3 (StatefulSet-shaped) | drive-cycle model, ordinal identity claim, store-and-forward 20k readings |
| `ingest-api` | FastAPI + nats-py | 2, HPA→4 on CPU | binds `127.0.0.1`; identity from Envoy cert CN |
| Envoy | `envoyproxy/envoy:v1.32` | sidecar | mTLS termination; 2 clusters, 2 listeners |
| `nats` | `nats:2.10-alpine` | **1**, `tier: state` | JetStream FILE store, 5Gi PVC |
| `stream-processor` | Python + psycopg3 | **1→6 via KEDA** | pull consumer + 60s SQL rollup ticker |
| `timescaledb` | `timescale/timescaledb:2.17.2-pg16` | **1**, `tier: state` | 20Gi RWO PVC, 500m/1Gi req, 4Gi limit |
| `fleet-api` | FastAPI + psycopg3 | 2 | JWT (Keycloak) → owner/admin/operator |
| `web-ui` | nginx + vanilla JS | 2 | fleet grid, detail, alerts inbox |
| `grafana` | `grafana/grafana:11.4.0` | 1 | anonymous Admin, served under `/grafana` |
| `pg-backup` | CronJob | — | nightly `pg_dump -Fc`, 7-day retention |

**Dependencies (manual CVE review — `pip-audit`/`trivy` unavailable):**
`fastapi==0.115.6`, `uvicorn[standard]==0.34.0`, `psycopg[binary]==3.2.3`,
`psycopg-pool==3.2.4`, `nats-py==2.9.0`, `prometheus-client==0.21.1`,
`httpx==0.28.1`, `pydantic>=2.7,<3`, `pydantic-settings>=2.2,<3`,
`fabrictestbed-extensions>=1.7,<2`.

## 3. Phase 0 baseline — reproduce exactly before claiming a regression

| Check | Command | Result |
|---|---|---|
| Unit tests | `python -m pytest tests/ -v` | **62 passed in 0.51s** |
| `kind` overlay render | `kubectl kustomize --load-restrictor LoadRestrictionsNone deploy/k8s/overlays/kind` | **OK — 48 resources** |
| `fabric` overlay render | same, `overlays/fabric` | **OK — 47 resources** |
| Envoy config | `docker run --rm -v .../envoy.yaml:... -v <tls>:... envoyproxy/envoy:v1.32-latest --mode validate -c /etc/envoy/envoy.yaml` | **`configuration ... OK`** (2 clusters, 2 listeners) |
| Lint | — | **N/A — none configured** |
| Type check | — | **N/A — none configured** |

Notes on the baseline:
- Envoy validation above used the **existing** `tools/certs/out/` material, staged
  644 into a temp dir. CI regenerates via `./tools/certs/make-ca.sh 1`; we
  deliberately did **not**, to avoid invalidating local certs.
- Local Python is **3.14.3**; services target **3.12** (Dockerfiles + CI). The local
  test baseline is therefore not CI-identical.
- `docker info` reports 12 containers, **0 running** (stopped Compose stack).

## 4. Tooling

| Available | Missing (do not install) |
|---|---|
| `python -m pytest` 9.2.0 | `ruff`, `mypy` — **and the repo configures neither** |
| `kubectl` v1.36.1 + Kustomize v5.8.1 | `kustomize`, `kubeconform`, `kubeval` |
| `helm` v4.3.2 | `shellcheck`, `trivy`, `pip-audit` |
| `docker` 29.8.1 (daemon up) | |

Consequences: manifest validation is **render-correctness only** — without
`kubeconform` there is no offline API-schema validation, and `kubectl apply
--dry-run=client` on 1.36 wants server OpenAPI for strict mode. Shell review is
manual at shellcheck level. Dependency CVE review is manual.

## 5. Guardrails — binding on every agent

1. **No FABRIC mutation and no FABRIC API calls at all.** Never create, modify,
   renew, delete or query real slices. Never call `fablib`. **Never activate or
   invoke `.venv-fabric/`.** Review `deploy/fabric/fleetctl.py` statically; test only
   with mocks/stubs or documented dry-run flags.
2. **No `kubectl apply/delete/patch/create` against any cluster.** Offline validation
   only. **Never set `KUBECONFIG`, never pass `--kubeconfig`, never read
   `deploy/fabric/kubeconfig`.** (No kube context is currently configured — keep it
   that way.)
3. **Never read, print, move or commit secrets.** Off-limits:
   `deploy/fabric/fabric_rc.txt`, `deploy/fabric/kubeconfig`,
   `deploy/k8s/overlays/*/secret.env`, anything under `tools/certs/out/`.
   `*.example` files are fine. A hardcoded secret is CRITICAL — **report its location
   only, never its value.**
4. **Do not disturb local Docker state.** No `fc.sh nuke`/`down`, no
   `docker compose down`, `docker rm`, `docker volume rm`, no image pruning.
5. **Reviewers are read-only.** No `Edit`/`Write`/`NotebookEdit`, no mutating shell
   command. Return findings in your final report; the lead merges them.
6. **No public-behavior or API-contract change** unless a finding requires it — and
   flag every such change explicitly.
7. If a tool is missing, say so and continue. **Do not stall. Do not install anything.**

Verified-clean already (do not re-report as findings): `fabric_rc.txt`, `kubeconfig`,
`secret.env` and all key material under `tools/certs/out/` are untracked and
gitignored; `.gitignore` covers them with comments explaining why.

## 6. Ownership map — every tracked file has exactly one primary reviewer

| Agent | Primary files |
|---|---|
| **A1** | `services/ingest-api/**` (incl. `Dockerfile`, `requirements.txt`), `libs/fc_common/**`, `deploy/envoy/envoy.yaml` |
| **A2** | `services/stream-processor/**` (incl. `Dockerfile`, `requirements.txt`), `db/migrate.sh`, `db/migrations/*.sql` |
| **A3** | `services/fleet-api/**`, `services/web-ui/**` (incl. `nginx.conf`, `public/*`), `deploy/compose/web-ui-gateway.conf` |
| **A4** | `services/vehicle-sim/**`, `tests/unit/**`, `fc.sh`, `Makefile`, `tools/certs/make-ca.sh`, `deploy/compose/docker-compose.yml`, `.github/workflows/ci.yml`, `.dockerignore`, `.env.example`, `.gitignore`, `.gitattributes`, `README.md` — **plus a cross-cutting consistency pass over all 5 Dockerfiles** (base-image pinning, non-root, layer order); name the owning service when you do |
| **B1** | `deploy/k8s/base/{kustomization,fleet-api,grafana,ingest,migrate-job,nats,pg-backup,processor,timescaledb,vehicle-sim,web-ui}.yaml`, `deploy/k8s/overlays/kind/**`, `deploy/kind/cluster.yaml`, `deploy/k8s/README.md` |
| **B2** | `deploy/k8s/base/ingress.yaml`; **cross-cutting read** of all base manifests for topology/bottleneck/scaling findings |
| **B3** | `deploy/k8s/base/{namespace,networkpolicy,certs}.yaml`, `deploy/grafana/**`; **cross-cutting** security-field and observability review |
| **C** | `deploy/fabric/**`, `deploy/k8s/overlays/fabric/**` |

**Field-level split where B agents share a file:** B1 owns resources/limits/QoS,
probes, shutdown, rollout strategy, PDB, replicas and scheduling. B3 owns
`securityContext`, PSS, RBAC, serviceAccount and observability fields. B2 owns
topology, bottleneck and scaling conclusions and does not file per-field findings.

Not reviewed: `FleetController.pdf` (binary original outline);
`docs/TECHNICAL_PLAN.md` is the spec — read by all, owned by the lead.

## 7. Finding format — no exceptions

```
[ID] [SEVERITY] [team] file:line — problem — why it matters — proposed fix — how to verify
```

IDs: `A-001`, `B-001`, `C-001`. **No finding without a file:line location and a
concrete fix.** Return them in your final report; do not write to any file.

Severity rubric, calibrated across teams:

| Severity | Meaning |
|---|---|
| **CRITICAL** | exploitable, data-losing, or credential-exposing *now* |
| **HIGH** | silent failure, data loss under plausible load, or a security gap behind a flag |
| **MEDIUM** | correctness/robustness/cost defect with a workaround |
| **LOW** | quality, naming, dead code, docs |
| **ACCEPTED-RISK** | `TECHNICAL_PLAN.md` documents it as a deliberate staged tradeoff |

**On ACCEPTED-RISK:** tag rather than rate. Cite the plan section that documents it
and the phase that remediates it. Known examples: `INGEST_ALLOW_INSECURE_IDENTITY=true`,
`FLEET_ALLOW_DEV_IDENTITY=true`, anonymous Grafana with `Admin` role, the
single-replica data tier, narrow `(metric, value)` rows. **You must escalate one to a
real severity if the documented remediation looks insufficient, or if a cheaper fix
exists than the plan assumes.** An accepted risk is not a silenced one. Do not simply
restate the plan's own §G1–G7 known-gaps table back to us.

## 8. Shared assumptions for Team B — fixed so the three agents compose

- **Pricing:** AWS EKS, `us-east-1`, on-demand, Nov 2025 public list. Control plane
  $0.10/hr. State every assumption; show your arithmetic.
- **Node baseline:** the FABRIC shape — 5 VMs, 18 vCPU / 38 GB RAM / 250 GB disk
  (`cp-1` 4/8/50, `edge-1` 2/4/20, `worker-1` 4/8/40, `worker-2` 4/8/40,
  `state-1` 4/10/100) mapped to nearest EC2 instance types.
- **Load model:** 10 metrics × 1 Hz = **10 rows/s per vehicle**; batch interval 2 s
  (Compose default 10 s). Curve points at **50 / 500 / 5,000 / 50,000** vehicles.
- **Storage model:** plan §6.4's own figure — ~70 B/row with index overhead,
  ~3–4 GB/day at 50 cars.
- Any deviation from the above must be stated explicitly in your report.
