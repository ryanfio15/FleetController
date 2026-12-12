# `docs/report/results/` — the evidence behind every number in the report

This directory holds the **raw, unedited output** of every command used to
measure the system for `FleetController.docx`. Nothing in here is a summary
written from memory. Each file is what the terminal actually printed, kept
exactly as it came out.

The point is traceability. If the report claims the pipeline wrote 502.72
readings per second at 50 vehicles, you can open the file that says so, see the
two database queries that produced it, see the timestamps, and do the division
yourself.

**All of it was measured on the FABRIC five-node RKE2 cluster.** None of it came
from the local `kind` cluster or from Docker Compose. That distinction mattered
enough to be a requirement of the work.

Parent: [`docs/report/README.md`](../README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../TECHNICAL_PLAN.md)

---

## What a file in here looks like

Every capture starts with a short header of `#` comment lines giving the exact
command, the UTC time it ran, and which cluster it ran against. Everything
after the header is verbatim output:

```
# command: kubectl -n fleet get pods -o wide
# captured: 2026-12-12T03:14:03Z
# cluster:  FABRIC five-node RKE2, via KUBECONFIG=deploy/fabric/kubeconfig
# NOTE: raw verbatim stdout follows. Do not reformat; docs/report/build_report.py
#   quotes these numbers.

NAME                          READY   STATUS      RESTARTS   AGE   IP           NODE
ingest-55b74645df-5wm5k       2/2     Running     0          41m   10.42.1.10   edge-1
...
```

Some files also carry a short block of `#` arithmetic at the bottom, showing
how a derived figure (a rate, a percentage, a count of missing seconds) was
computed from the raw numbers above it. Those blocks are the only commentary
inside a capture, and they are written for the next agent rather than for a
reader of the report.

---

## The 22 files, by phase

The numbering is chronological. The whole run took about an hour, from
03:14 UTC to 04:09 UTC on 12 December 2026.

### Baseline — what the cluster looked like before anything was touched (01–10)

| File | What it captured |
|---|---|
| `01-baseline-nodes.txt` | All five nodes with their labels: `cp-1` control, `edge-1` edge, `worker-1` and `worker-2` pipeline, `state-1` state. |
| `02-baseline-pods.txt` | Every pod and the node it was on. This is the placement Figure 2 of the report draws. |
| `03-baseline-workloads.txt` | Deployments, StatefulSets and Jobs, with the exact container image tags. This is where the report's provenance line comes from. |
| `04-baseline-autoscalers.txt` | Both autoscalers, plus a full description of the ingest one showing it pinned at its ceiling. |
| `05-baseline-pvc.txt` | Every storage claim and volume, including the two that were unbound at the time. |
| `06-baseline-services.txt` | Every service with its ports, plus the single Ingress and its three paths. The services table in the report is built from this. |
| `07-baseline-prometheus-pending.txt` | Why Prometheus has never started: its claim names no storage class and the cluster has no default one. |
| `08-baseline-rows.txt` | Two database row counts exactly 60 seconds apart, and the rate derived from them. |
| `09-baseline-nats-stream.txt` | The message broker's full internal state, read through its monitoring port. |
| `10-baseline-pytest.txt` | The unit test suite's output: 1 failed, 762 passed, 3 skipped. The single failure is pre-existing and unrelated to this work; the header says so. |

### Scaling — growing the fleet from 3 to 50 vehicles (11–15)

| File | What it captured |
|---|---|
| `11-scale-10.txt` | The cluster at 10 vehicles. Also contains a correction block explaining why counting failures by searching logs for "503" gave four false positives. |
| `12-scale-25.txt` | The cluster at 25 vehicles. |
| `13-scale-50.txt` | The cluster at 50 vehicles, the maximum the system allows. |
| `14-scale-summary.txt` | The ramp table the report prints, plus ten numbered findings derived from the three captures above. |
| `15-scale-cap-refusal.txt` | What happens when you ask for 51 vehicles: it refuses with exit code 2 and explains why, without touching the cluster. |

### Self-healing — deleting a pod while the fleet was running (16–18)

| File | What it captured |
|---|---|
| `16-selfheal-processor.txt` | Killing the stream processor: how fast it came back, the queue depth throughout, and a second-by-second histogram proving no gap in the data. |
| `17-selfheal-ingest.txt` | Killing the busiest ingest pod, the same way. Also records that the replacement pod received no traffic at all. |
| `18-selfheal-summary.txt` | Both results side by side, with a warning that the two recovery times measure different things and must not be compared. |
| | |

### Persistence — restarting the two stateful pods under load (19–21)

| File | What it captured |
|---|---|
| `19-persist-timescaledb.txt` | Restarting the database. Includes the moment the autoscaler reacted to the backlog, captured before it expired. |
| `20-persist-nats.txt` | Restarting the message broker, including the 43 rejections it caused and the three independent ways they were counted. |
| `21-persist-summary.txt` | Both restarts in one table, what each proved, and what was still not proved. |

### Restore — putting the cluster back as it was found (22)

| File | What it captured |
|---|---|
| `22-restore-and-final-state.txt` | Scaling back to 3 vehicles, the final state of everything, and a numbered list of exactly how the cluster differs from the baseline and why. |

### Forcing the autoscaler, and chasing the replay guarantee (23–28)

Added after the first five phases, once the human authorised two experiments
that had been left as open questions.

| File | What it captured |
|---|---|
| `23-keda-replay-baseline.txt` | Scaling back up to 50 vehicles and holding, so there would be enough traffic to build a real backlog. |
| `24-keda-replay-outage.txt` | Stopping the writer for about two minutes and watching the queue grow: 300, 647, 997, 1,344, 1,694, 2,044, 2,394, 2,744, 3,092 messages. Also confirms no vehicle was refused during it. |
| `25-keda-scaleup.txt` | Restarting the writer and catching the autoscaler reacting, sampled every eight seconds. Records the peak replica count actually reached — four, not the configured six — and why. |
| `26-jetstream-replay.txt` | The message-replay question, including the addendum that settles it. |
| `27-noloss-noduplicates.txt` | No readings lost, no duplicate rows, no writer restarts, no error lines, across the whole experiment. |
| `28-keda-replay-restore.txt` | Putting everything back, with each item verified rather than assumed — including proof that the writer's NetworkPolicy was never touched. |

`README.md` — this page — is the only file here that is not a capture.

---

## Two measurement lessons from these files

Both cost real time to learn and are worth carrying into any future work.

### The redelivery gauge is the wrong instrument

The broker reports `num_redelivered`, and it read zero at every sample of all
five failure injections. That looked like a definitive negative. It was not:
the figure is **instantaneous**, counting only messages that are redelivered
*and still unacknowledged at the moment you look*, and the samples here are
eight to fifteen seconds apart.

The consumer also keeps two counters that only ever increase — how many
deliveries it has made, and how far through the stream it has reached. On a
consumer that has never redelivered anything, those are equal. On this one they
differ by three, and diffing every earlier capture shows exactly when the gap
opened. **Compare the cumulative counters; do not sample the gauge.**

### Stopping a consumer completely cannot produce a redelivery

The two-minute outage was designed to force replay, being four times the
30-second acknowledgement deadline. It produced none, for a reason that is
obvious in hindsight: pausing the writer to zero replicas removes the consumer
altogether, so nothing is in flight and nothing can miss a deadline. The count
of unacknowledged deliveries was zero at every single sample.

To see replay you need the consumer **alive but unable to finish its work** —
which is what the database restart accidentally produced, and which is why the
three redeliveries are in that window and nowhere else.

---

## How these were produced

Read-only `kubectl`, `psql` and `wget` commands, run from the repository root
with the FABRIC kubeconfig exported:

```bash
export KUBECONFIG=deploy/fabric/kubeconfig
timeout 30 kubectl -n fleet get pods -o wide
```

Three commands did change the cluster, all deliberately and all reversed:
scaling the simulated fleet up and back down, and deleting four pods to see
them recover. No manifest was edited, nothing was applied, and nothing was left
running that was not running at the start.

---

## Gotchas and failure modes

### Do not reformat these files

They are evidence. Tidying the column alignment, wrapping a long line, or
"fixing" a typo in captured output destroys the thing that makes them useful.
If a capture is wrong, take a new one and add it with the next number.

### The database has no `postgres` user

This costs everyone one failed command. The roles are the least-privilege ones
created by the migrations. Read the credentials from the container's own
environment:

```bash
kubectl exec -n fleet timescaledb-0 -c timescaledb -- sh -c \
  'psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -t -c "SELECT count(*) FROM readings;"'
```

### There is no `nats` command inside the broker

The broker image ships the server only. Read its state over the monitoring port
with `wget`, which is present:

```bash
kubectl exec -n fleet nats-0 -- wget -qO- 'http://127.0.0.1:8222/jsz?streams=1&consumers=1'
```

### Never count failures by searching logs for a number

Searching the ingest logs for "503" reported four failures that never happened:
the digits appeared inside a 32-character hexadecimal batch identifier. The
correct count comes from the server's own counters. The full explanation is in
`11-scale-10.txt`, and it is worth reading before measuring anything similar.

### Always re-check the last second of a timing histogram

Three times during this run, a per-second histogram appeared to show a dip at
its final second. Every time, that was simply the second the query itself ran
in, still being written. Re-queried afterwards it was always complete. A report
that quoted the raw minimum would have claimed data loss that did not happen.

### A second showing 490 readings instead of 500 is not data loss

At 50 vehicles the system writes 500 readings a second: fifty cars, ten metrics
each, once a second. Scattered seconds show 490 instead. That is exactly one
vehicle's ten metrics, and it is the simulators' own timing, not the pipeline
dropping anything. Two things prove it. The pattern appears just as often in
quiet windows with no failure injected — 41 seconds out of 590 in one ten-minute
sample — and **no second anywhere ever exceeds 500**. Real loss during an outage
would cluster around that outage and be followed by catch-up seconds above 500.
Each simulator's sampling loop is a one-second sleep plus its own work, so it
produces marginally fewer than one sample per wall-clock second and occasionally
skips one. It works out at 0.14% of readings.

### Three files contain visible CORRECTION blocks, deliberately

Where a first attempt at a measurement was wrong, the wrong result was left in
place and a correction written underneath it, rather than quietly deleted:

- `11-scale-10.txt` — the "search the logs for 503" method, and why it is wrong.
- `16-selfheal-processor.txt` — a bug in the script that summarised the
  histogram, which briefly reported every second as missing. The raw rows were
  always correct; only the summary was wrong.
- `19-persist-timescaledb.txt` — a query that asked for a database column that
  does not exist, with the real table shape and the corrected query beneath it.

Do not tidy these away. A reader who can see what was wrong and how it was
caught can trust the numbers that were not corrected.

### Put a timeout on every cluster command

The connection to this cluster runs through an SSH tunnel that can stall. Every
command in here was run as `timeout 30 kubectl ...` for that reason. Without
it, a stalled call hangs indefinitely and you cannot tell it apart from a slow
one.

### These numbers are a snapshot

Everything here describes one hour on one day, against a cluster running image
tag `sha-c628ecd6…`, three commits behind the branch head at the time. Re-run
the measurements and the numbers will differ. If you do, update the report's
provenance line as well.

---

## Related reading

- [`docs/report/README.md`](../README.md) — how the report is built from these
  files
- [`docs/TECHNICAL_PLAN.md`](../../TECHNICAL_PLAN.md) — the design these
  measurements test
- [`deploy/k8s/README.md`](../../../deploy/k8s/README.md) — the manifests, and
  the list of things that will bite you when operating this system
- [`deploy/fabric/README.md`](../../../deploy/fabric/README.md) — how the
  FABRIC cluster is provisioned in the first place
