# `review/` — the code-review record

A written record of a full code audit of FleetController: what was found, how it
was triaged, what was decided, and what was deliberately left alone.

This directory holds **documents, not code.** Nothing here runs, and nothing in
the running system depends on it. It exists because the reasoning behind a fix
is more perishable than the fix, and because an agent arriving later needs to
know which problems were already considered.

Parent: [repository README](../README.md) · Child:
[`phase2-wave1/`](phase2-wave1/README.md)

---

## Why this is in version control

Three reasons:

1. **Findings are cited from code.** Comments across the repository reference
   identifiers like `A-203`, `B-206` and `B-214`. Without this directory those
   references point at nothing.
2. **It records what was *not* done, and why.** That is the most valuable part.
   An agent that does not know a path was already considered and rejected will
   re-litigate it, or worse, half-implement it.
3. **The audit was interrupted repeatedly.** The notes were kept on disk
   precisely because agent context does not survive a session boundary but the
   working tree does.

---

## Contents

### The Phase 0 and Phase 1 record

| File | What it is |
|---|---|
| `00-inventory.md` | The baseline: architecture, the file inventory, the severity rubric, and the ownership map. **Every review agent received this plus the technical plan.** |
| `findings.md` | The triaged master list — the Phase 1 gate |
| `findings-A1.md` … `findings-A4.md` | Raw findings from the four "A" reviewers |
| `findings-B1.md` … `findings-B3.md` | Raw findings from the three "B" reviewers |
| `findings-C.md` | Raw findings from reviewer C |

### Phase 2

| Directory | What it is |
|---|---|
| [`phase2-wave1/`](phase2-wave1/README.md) | The first fix wave: per-area reviews, the lead decision ledger, and the commit plan |

---

## How the audit was organised

The branch is `review/full-audit`, forked from `main` at a clean tree.

```
Phase 0   inventory and baseline          -> 00-inventory.md
Phase 1   eight reviewers, in parallel    -> findings-{A1..A4,B1..B3,C}.md
          triage and deduplication        -> findings.md
          user sign-off on scope
Phase 2   fix waves                       -> phase2-wave1/
```

**Eight reviewers, about 8,000 lines of notes, 87 tracked files.**

### The triaged totals

| Severity | Count |
|---|---|
| **Critical** | **4** |
| **High** | **46** |
| **Medium** | **92** |
| **Low** | **44** |
| **Total** | **186** |
| Accepted risk, not escalated | 7 |

Per reviewer: A1 17 · A2 25 · A3 20 · A4 37 · B1 16 · B2 14 · B3 22 · C 32,
plus merges.

Ten findings were pre-seeded into the audit to test the reviewers themselves.
All ten were adjudicated: **nine confirmed** — four of them *understated* — and
**one refuted**.

---

## Reading a finding identifier

Identifiers appear throughout the codebase and are the main reason this
directory exists.

| Form | Meaning |
|---|---|
| `A-203` | Finding 203, from reviewer group A |
| `B-214` | Finding 214, from reviewer group B |
| `P-10` | A pre-seeded finding — this one was refuted |
| `CL-4` | A *cluster* of related findings, fixed together |
| `F1`, `F4` | A Phase 2 fixer's working notes |

To look one up: search `findings.md` first for the triaged verdict, then the
relevant `findings-*.md` for the raw reasoning.

```bash
grep -rn "B-214" review/ --include=*.md
grep -rn "B-214" . --include=*.yaml --include=*.py
```

---

## The findings most worth knowing about

These come up repeatedly in code comments, and several are still open.

| Finding | Subject | Status |
|---|---|---|
| **A-203** | The read path's default role was `admin`, so a credential-less request was authorised over the whole fleet | Fixed — the default is now `owner`, and the one write is gated on a verified caller |
| **B-202** | **Envoy never reloads its certificate**, so renewal at day 60 becomes an outage at day 90, with green pods and no alert | **Open.** The fix is Envoy's secret discovery service with a watched directory. |
| **B-206** | Every pod used the `default` service account with an automounted API token | Fixed — a named account per workload, with the mount disabled |
| **B-207** | No metrics or alerting existed | Fixed — Prometheus plus alert rules |
| **B-214** | **The root certificate authority key lives in the application namespace**; possession of it mints a certificate for any vehicle | **Partially addressed.** Shortened to two years with real key rotation; the durable fix is a separate namespace. |
| **A-103** | Alert escalation needed to update an open row in place rather than widening the uniqueness index | Fixed in the processor, deliberately **not** in the schema |
| **B-107** | NodePort 30443 listens on all five FABRIC nodes, but only edge-1's address is in the certificate — the platform offers a failover path the certificate forbids | Open; recorded |
| **CL-4** | Retention, compression, continuous aggregates and least-privilege roles | Fixed — migration 004 |
| **CL-5** | Image pinning | Fixed — Envoy is pinned by digest |

**B-202 and B-214 are the two to know.** Both are documented at the point in the
manifests where they matter, and both are the kind of fault that produces a
healthy-looking system.

---

## The conventions this record follows

Worth copying if you add to it.

- **Findings record what was deliberately not done.** `certs.yaml`'s header is
  the model: three rejected options, each with the reason and with what would
  have to be true to adopt it.
- **An unverifiable change is not made on reasoning alone.** The intermediate
  certificate authority was rejected because its correctness depends on
  behaviour that needs a live cert-manager to confirm, and the review had no
  cluster. If the chain were wrong, every handshake in the system would fail.
- **Accepted risks are stated, not hidden.** Seven were accepted without
  escalation; one — B-202 — was later escalated *out* of accepted-risk when the
  argument for accepting it turned out to be right about the symptom and wrong
  about the conclusion.
- **Severity is about blast radius, not effort.**

---

## If you are fixing a finding

1. Read the triaged entry in `findings.md`, then the raw entry.
2. Check [`phase2-wave1/`](phase2-wave1/README.md) — it may already be decided,
   assigned, or deliberately deferred.
3. Follow [`CLAUDE.md`](../CLAUDE.md): agree the scope first, document for the
   next agent, and write an exhaustive commit message **citing the finding
   identifier**.
4. Leave a comment at the point in the code where the fix matters, naming the
   finding and the failure it prevents. That is the house style and it is why
   these identifiers are findable.
5. Update the finding's status here.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| A code comment cites an identifier you cannot find | It may be a cluster (`CL-n`) or a fixer's note (`F1`) rather than a finding | `grep -rn` across the whole directory |
| A finding appears fixed but the comment says otherwise | Some were partially addressed — B-214 in particular | Read the full entry, not the summary line |
| You cannot tell whether a design choice is deliberate | The plan holds design, this directory holds review decisions | Check [`docs/README.md`](../docs/README.md) too |
| A fix seems obviously missing | It may be an explicitly accepted risk | Search for it before fixing; then agree the scope |

---

## Related reading

- [`phase2-wave1/README.md`](phase2-wave1/README.md) — the fix wave
- [`docs/README.md`](../docs/README.md) — the design record these findings test against
- [`CLAUDE.md`](../CLAUDE.md) — the rules for fixing anything found here
- [`deploy/k8s/base/README.md`](../deploy/k8s/base/README.md) — where B-202, B-206 and B-214 are documented in place
