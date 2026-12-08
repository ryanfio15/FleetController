# `review/phase2-wave1/` — the first fix wave

The working record of Phase 2, wave 1: the fixers' reports, the independent
re-reviews of their work, the lead's decision ledger, and the commit plan.

About 7,000 lines of notes. Like its parent, this directory holds **documents,
not code.**

Parent: [`review/README.md`](../README.md)

---

## Contents

### Planning and decisions

| File | Lines | What it is |
|---|---|---|
| `lead-decisions.md` | 205 | **Start here.** Every decision the lead made, every item escalated to the user, and every cross-wave dependency. |
| `commit-plan.md` | 145 | The commit order — one finding per commit, chosen so each leaves the test suite green |

### Fixer reports

Each fixer owned a slice of the tree and reported what they changed, with a
map from each change to the finding it closes.

| File | Lines | Slice |
|---|---|---|
| `F1.md` | 204 | `services/ingest-api/`, `libs/fc_common/`, `deploy/envoy/envoy.yaml` |
| `F2.md` | 161 | A second area |
| `F3.md` | 183 | A third area |
| `F4.md` | 313 | The largest slice |
| `F7.md` | 148 | A later slice |

### Independent re-reviews

A different agent re-reviewed each fixer's work. Crucially, they reviewed the
**diff**, not the fixer's report — a review of the report would only confirm
that the fixer described their own work accurately.

| File | Lines | Reviewed |
|---|---|---|
| `review-A1.md` | 892 | F1's slice |
| `review-A2.md` | 1,239 | — |
| `review-A3.md` | 972 | — |
| `review-A4.md` | 626 | — |
| `review-B2.md` | 735 | — |
| `review-C.md` | 1,263 | — |

---

## How the wave was run

```
1. The lead assigns findings to fixers, one slice of the tree each.
2. Each fixer works in batches, reporting a hunk-to-finding map.
3. A DIFFERENT agent re-reviews the diff and returns APPROVE or objections.
4. Nothing is committed until its reviewer has returned APPROVE.
5. The lead orders the commits so that each one leaves the suite green.
```

### Three properties of this process worth copying

**Reviewers read the diff, not the report.** `review-A1.md` says so explicitly in
its own header. A fixer's report is their account of their work; the diff is the
work.

**Ownership is explicit, and reviewers do not rule outside it.** A reviewer who
found a problem in a finding assigned to someone else recorded an **objection
with no verdict**, rather than ruling on it. That keeps one finding from having
two conflicting resolutions.

**A baseline is protected at every step.** The commit plan names what must stay
true: Phase 0's passing count, both kustomize overlays rendering, and the Envoy
configuration validating. At the time the plan was written the tree was at 386
passed, 5 skipped, 0 failed — and the diff was byte-identical with and without
the reordering, which is how the plan proves the commit order changes nothing
but history.

---

## Why these notes are on disk rather than in a conversation

Stated plainly in `lead-decisions.md`: the pass was **interrupted by session
limits four times**, and agent context does not survive that. The working tree
and these files do.

This is the practical argument for the repository's documentation rules. An
agent resuming this work reads `lead-decisions.md` and knows what was decided,
what is still escalated, and what depends on what — none of which was
recoverable from the code alone.

---

## The user sign-off decisions

Four questions were escalated at the Phase 1 gate, and **all four were answered
at fullest scope.** They are the reason several parts of the system look the way
they do:

| Question | Answer | What it produced |
|---|---|---|
| **Data tier** | "Move both off state-1" | The backup moved to a pipeline node, NATS moved to a pipeline node, and state-1 tainted — so nothing lands there without asking |
| **Write path** | "All three" | `DiscardPolicy.NEW` on the stream, a dead-letter queue with error classification, and readiness decoupled from NATS |
| **Security defaults** | "All of it" | Grafana's anonymous role dropped from admin to viewer, dashboard owner-scoping, and the rest of the fail-closed defaults |
| *(fourth)* | Fullest scope | Recorded in the ledger |

The write-path answer is why `services/stream-processor/` classifies database
errors into retry, dead-letter and unknown, and why `ingest-api` reports ready
while the buffer is down.

---

## Reading these documents

```bash
# What was decided, and what is still open
less review/phase2-wave1/lead-decisions.md

# Everything about one finding, across the whole record
grep -rn "A-203" review/

# What a fixer changed, and what their reviewer said
less review/phase2-wave1/F1.md
less review/phase2-wave1/review-A1.md
```

Identifier forms are explained in [`review/README.md`](../README.md) — `A-203`
and `B-214` are findings, `CL-4` is a cluster, `F1` is a fixer's notes, `P-10`
is a pre-seeded finding.

---

## If you are continuing this work

1. **Read `lead-decisions.md` first.** It is the only place that records what is
   still escalated and what has a cross-wave dependency.
2. Check `commit-plan.md` for whether a finding already has an assigned commit
   position.
3. Do not commit a fix whose re-review has not returned APPROVE. That is the
   process rule this wave ran on.
4. Follow [`CLAUDE.md`](../../CLAUDE.md): agree the scope and freeze it, then use
   the orchestrator-and-worker split.
5. Keep the convention of recording what you **deliberately did not do**. That
   is what makes these notes worth more than the diff they describe.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| Two documents disagree about a finding | One is a fixer's report and one is the re-review | The re-review's verdict is authoritative; the ledger records the final decision |
| A finding has an objection but no verdict | Deliberate — the reviewer did not own it | Find the owning reviewer's file |
| A fix described here is not in the code | It may not have been committed yet; nothing lands without an APPROVE | Check `commit-plan.md` and the git log |
| The passing test counts here do not match today's | These are historical baselines from when the plan was written | Today's count is in [`tests/README.md`](../../tests/README.md) |

---

## Related reading

- [`review/README.md`](../README.md) — the Phase 0 and Phase 1 record, and the finding index
- [`docs/README.md`](../../docs/README.md) — the design record these findings test against
- [`CLAUDE.md`](../../CLAUDE.md) — the rules for continuing this work
- [`tests/README.md`](../../tests/README.md) — the suite the commit plan protects
