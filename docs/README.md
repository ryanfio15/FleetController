# `docs/` — the design record, and the final report

Two things live here. `TECHNICAL_PLAN.md` is the authoritative design record for
the whole project: staging, risks, schema, security model, and a phase-by-phase
plan. [`report/`](report/README.md) is the toolchain that builds the written
final report from measurements taken on the real cluster.

The difference is worth stating once. The plan says what the system is **meant**
to do and why. The report says what it **actually did** when it was measured,
and keeps the raw command output to prove it.

Parent: [repository README](../README.md) · Child:
[`report/`](report/README.md)

---

## Contents

| File | Lines | What it is |
|---|---|---|
| `TECHNICAL_PLAN.md` | 836 | The technical plan |
| [`report/`](report/README.md) | — | Builds `FleetController.docx`: the report script, the two figure scripts' output, and 22 files of raw measurement captures from the FABRIC cluster |

---

## What `TECHNICAL_PLAN.md` is for

The repository README tells you **how to run** FleetController. The technical
plan tells you **why it is built the way it is**.

It is the document to read before making an architectural change, and it is
referenced by section number from comments throughout the codebase — you will
see `docs/TECHNICAL_PLAN.md §6.1` in a manifest or a Python module, pointing at
the reasoning behind a specific decision.

### Its audience

Mixed, and deliberately so. It is a design record rather than a tutorial or a
reference manual, so it keeps a more formal voice than the READMEs. **Leave that
voice intact** when editing it — the project's documentation rules ask for verbose
human-facing prose in READMEs and dense agent-facing comments in code, and this
file is neither. It is the third category.

---

## How it is organised

Section numbers are stable and are cited from code, so they are effectively an
API. The sections referenced most often:

| Section | Subject | Cited from |
|---|---|---|
| §2 | Architecture and roles | The read path's role model |
| §3 | Staging: Compose → `kind` → FABRIC, and why that order | [`deploy/README.md`](../deploy/README.md) |
| §4 | Project rules — notably **one copy of anything load-bearing**, and **configuration as environment variables under one prefix per service** | Nearly everything |
| §5.2 | The database schema and why `readings` is narrow | [`db/migrations/`](../db/migrations/README.md) |
| §6.1 | The ingest API contract and the order its checks run in | `services/ingest-api/`, `deploy/envoy/` |
| §6.3 | Why the consumer is stateless and the rollups are SQL | `services/stream-processor/` |
| §6.5 | The durable-buffer demonstration | `services/vehicle-sim/` |
| §6.6 | Authorisation: owner scoping, and 404 rather than 403 | `services/fleet-api/` |
| §6.7 | The web interface's three views | `services/web-ui/` |
| §7.1 | Transport security and the Envoy sidecar | `deploy/envoy/` |
| §7.2 | Device provisioning and 24-hour certificates | `deploy/k8s/base/certs.yaml`, `tools/certs/` |
| §7.3 | Secrets handling per environment | `deploy/k8s/overlays/` |
| §8.1 | Negative tests, including the mutual-TLS cases | `tests/unit/test_envoy_config.py` |
| §8.2 | Chaos cases | [`deploy/k8s/README.md`](../deploy/k8s/README.md) |
| §10 | The FABRIC node layout, and the accepted single point of failure | `deploy/fabric/`, `deploy/k8s/overlays/fabric/` |
| §14 | Lessons — notably **latency floors**, the project's own most-cited lesson | `README.md`, `services/stream-processor/` |
| §16 | Documented Stage 0 trade-offs | `services/ingest-api/app/settings.py` |
| §G2, §G7 | Resolved open questions: device provisioning, and the StatefulSet correction | `db/migrations/003`, `services/vehicle-sim/` |

### The two rules from §4 worth memorising

1. **One copy of anything load-bearing.** The Envoy configuration, the
   migrations and the Grafana provisioning each exist once, and Kubernetes
   generates ConfigMaps directly from those single copies. This is why
   `kubectl apply -k` does not work — see
   [`deploy/k8s/README.md`](../deploy/k8s/README.md).
2. **Configuration arrives as environment variables under one prefix per
   service**, and that prefix is the service name. This is also why the project
   is unusually exposed to Kubernetes' legacy service-link variables, and why
   `enableServiceLinks: false` is set.

### The lesson from §14

"Latency floors": `SIM_BATCH_SECONDS` and `PROCESSOR_FETCH_TIMEOUT_SECONDS` each
put an independent floor under end-to-end latency, and **neither reports an
error** when it pushes the system past its 5-second target.

The plan generalises this to a class — **an expiry or a delay that is never an
error condition** — and the class keeps recurring. The Envoy certificate that is
never reloaded is the same shape: a green pod, green probes, and no data. Worth
reading before adding anything time-dependent.

---

## Keeping it accurate

The plan is a living document, not a historical artefact. When a decision in it
changes:

1. Update the section rather than contradicting it elsewhere. A comment in code
   that disagrees with the plan is a defect in one of the two.
2. **Do not renumber sections.** They are cited from code comments across the
   repository; renumbering silently breaks every reference.
3. If a plan section is superseded, say so in the section, with what replaced it.
   The repository's convention is to record what was deliberately *not* done,
   and why — the same discipline applies here.
4. Where a plan claim has been verified against a running system, say how it was
   verified. The Stage 0 and `kind` verification tables are the model.

---

## The other written record

The plan holds the *design*. The code-review findings and decisions are a
separate record in [`review/`](../review/README.md), and the two cross-reference
each other: findings carry identifiers like `A-203` and `B-214`, and the plan is
cited in the findings as the justification being tested.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| A code comment cites a section that does not match | Sections were renumbered, or the plan changed without the comment | Fix whichever is wrong; do not renumber |
| A design decision appears in two places and they disagree | The plan was not updated | The plan is authoritative for design; update it and the comment together |
| You cannot find the reasoning for a decision | It may be in [`review/`](../review/README.md) rather than here | Findings record review decisions; the plan records design |

---

## Related reading

- [repository README](../README.md) — how to run the system
- [`review/README.md`](../review/README.md) — the code-review record
- [`CLAUDE.md`](../CLAUDE.md) — the documentation rules for this repository
- [`deploy/README.md`](../deploy/README.md) — the staging the plan's §3 describes
