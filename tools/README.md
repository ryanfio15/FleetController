# `tools/` — developer utilities

Scripts that help you work on FleetController but are not part of the running
system. Nothing here is deployed or packaged into an image.

Parent: [repository README](../README.md)

| Directory | What it is |
|---|---|
| [`certs/`](certs/README.md) | A local certificate authority, for the Docker Compose path |

---

## What belongs here

A script belongs in `tools/` if it is run **by a developer**, on demand, and
nothing in production depends on it.

| Does belong | Does not belong |
|---|---|
| Generating local development certificates | Anything a container runs — that goes in the service |
| One-off data or diagnostic helpers | Database migrations — those go in [`db/`](../db/README.md) |
| Code-generation or inspection utilities | Deployment configuration — that goes in [`deploy/`](../deploy/README.md) |

The task runner itself, `fc.sh`, lives at the repository root rather than here,
because it is the project's front door.

---

## Related reading

- [`certs/README.md`](certs/README.md) — the local certificate authority
- [`deploy/envoy/README.md`](../deploy/envoy/README.md) — what consumes those certificates
- [`deploy/k8s/base/README.md`](../deploy/k8s/base/README.md) — how certificates work in the cluster instead
