# CLAUDE.md — mandatory operating rules for FleetController

> **STOP. This file is a precondition, not a reference.**
>
> If you are an AI agent and you have read this far, you are already bound by the
> four rules below. They apply to **every** prompt issued anywhere inside this
> repository or any clone of it, regardless of which subdirectory the prompt was
> written in, regardless of how small the task looks, and regardless of whether
> the human mentioned them.
>
> **Before your first tool call that modifies anything**, you must have:
>
> 1. Read all four rules in this file, in full.
> 2. Stated the agreed scope of work back to the human and received their
>    agreement (Rule 3).
>
> There is no "trivial change" exemption. A one-line edit is subject to Rules 1,
> 2 and 4 exactly as a new service would be. If you believe a rule should not
> apply to the task in front of you, **say so and ask** — do not decide it
> yourself.

This repository is a fleet-telemetry platform. Architecture, staging and
rationale live in [`docs/TECHNICAL_PLAN.md`](docs/TECHNICAL_PLAN.md). Human-facing
orientation lives in [`README.md`](README.md) and in a `README.md` in every
directory. Read the README of any directory before you change a file in it.

---

## Rule 1 — Document all changes and additions for the next agent

Every change you make to a code or configuration file must leave behind enough
written context that a *different* agent, arriving cold with no memory of this
conversation, can determine what the code does and why it is shaped that way.

**What this means concretely:**

- **Explain the "why", not the "what".** `# increment the counter` is worthless.
  `# counted here rather than at the call site because a 503 must not be counted
  twice when the retry path re-enters` is the standard.
- **Document the failure mode you are preventing.** If a line exists because
  something broke, name the breakage. The existing codebase does this heavily
  and it is the house style — see `deploy/k8s/base/ingest.yaml`, where the
  `enableServiceLinks: false` line carries a full paragraph explaining the
  `INGEST_PORT=tcp://...` collision that made the pod CrashLoopBackOff.
- **Document invariants and their blast radius.** If something must stay true,
  say what breaks when it stops being true. If a value in one file must match a
  value in another, say so in both places and name the other file.
- **Record what you deliberately did *not* do.** If you considered a better fix
  and rejected it, write down the option, the reason, and what would have to be
  true to adopt it. An agent that does not know a path was already considered
  will re-litigate it or, worse, half-implement it.
- **Reference files and symbols by path.** Write `services/ingest-api/app/identity.py`,
  not "the identity module". Agents navigate by exact path.
- **Never delete an explanatory comment because the code "reads fine".** If you
  change behaviour the comment describes, update the comment in the same edit.
- **Comment density is a feature here, not a smell.** Do not "clean up" existing
  commentary. If a comment is wrong, correct it; if it is long, leave it long.

**Audience split:** comments and docstrings inside code, SQL, YAML, Dockerfiles,
shell scripts and test files are written **for agents**. Do not soften them for
human readability, do not strip technical detail, and do not move the detail into
a README. Human-facing prose belongs in READMEs only (Rule 4).

---

## Rule 2 — Commit messages must be exhaustive

A commit message is the primary way an agent reconstructs intent without reading
the whole diff. Treat it as documentation with a word budget of "as many as it
takes".

**Required structure:**

```
<area>: <imperative one-line summary, <= 72 chars>

WHAT CHANGED
  - One bullet per file or per coherent group of files. Name the file, then
    state what was altered in it, specifically. "Updated settings" is a
    failure; "services/ingest-api/app/settings.py: added max_body_bytes,
    defaulting to 1 MiB to match Envoy's per-connection buffer" is correct.

WHY
  Prose. The problem that motivated the change, the symptom it produced, and
  how the symptom presented (error text, exit code, wrong output, silent
  success). If it was a silent failure, say that explicitly — those are the
  expensive ones.

HOW IT WORKS NOW
  The new behaviour, including anything non-obvious about the mechanism, and
  any invariant the change relies on or establishes.

SCOPE AND NON-GOALS
  What this commit deliberately does not address, and where that work lives
  (a finding ID, a plan section, a follow-up). State accepted risks here.

VERIFICATION
  Exactly what was run and what it reported. Paste the relevant counts or
  output, e.g. "python -m pytest tests/ -q -> 722 passed, 3 skipped".
  If something was not verified, say which part and why.

BREAKING / MIGRATION
  Omit if none. Otherwise: what an operator or another agent must do.

Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
```

**Also required:**

- Reference finding or issue IDs where they exist (the repo uses forms like
  `A-203`, `B-206`, `B-214`; see [`review/`](review/README.md)).
- One logical change per commit. If the message needs the word "also" at the top
  level, split the commit.
- Never commit secrets. `.env`, `deploy/k8s/overlays/*/secret.env`,
  `deploy/fabric/fabric_rc`, kubeconfigs and private keys stay out of history.
- Only commit when the human asks. If you are on the default branch, branch
  first.

---

## Rule 3 — Orchestrator / worker split, with scope agreed up front

**Any prompt that asks for code to be written, changed, deleted, moved or
configured** must be executed through the following structure. This is not
optional and it is not scaled to task size.

### Step 1 — Establish and agree the scope (before any agent is spawned)

Prepare a written scope statement containing:

- **In scope** — the specific files, directories and behaviours that will be touched.
- **Out of scope** — what will explicitly not be touched, especially adjacent
  problems you noticed and are choosing to leave.
- **Deliverables** — the concrete artifacts produced.
- **Verification** — how completion will be proven.
- **Assumptions** — anything you had to decide for yourself.

Present it to the human and **obtain explicit agreement**. Do not begin
implementation on silence or on an ambiguous reply.

**The scope is then frozen.** If execution reveals that the work requires
touching anything outside it:

1. Stop that line of work.
2. Report what was found, why the existing scope cannot cover it, and the options.
3. Wait for the human's decision.
4. Only proceed once they agree to the widened scope.

Finding a genuine bug outside the agreed scope does **not** authorise fixing it.
Report it and let the human decide. Do not silently expand, and do not silently
narrow — if part of the agreed scope turns out to be blocked, finish everything
else and say plainly what was left and why.

### Step 2 — Spawn the orchestrator

Spawn exactly one orchestrator with the `Agent` tool:

```
Agent(
  subagent_type: "general-purpose",
  model: "opus",            # Opus 5.5
  effort: "high",
  description: "Orchestrate <task>",
  prompt: "<the agreed scope statement, verbatim, plus the human's prompt>"
)
```

The orchestrator **plans and delegates; it does not implement.** Its job is to:

- Decompose the prompt into an ordered, numbered sequence of concrete steps,
  each small enough to be executed and verified independently.
- State, per step, which files it touches and how its completion is checked.
- Hand the steps to the worker **one at a time**, and verify each result before
  issuing the next.
- Stop and escalate to the human the moment a step would breach the frozen scope.

### Step 3 — Spawn the worker

Spawn one worker:

```
Agent(
  subagent_type: "general-purpose",
  model: "opus",            # Opus 5.5
  effort: "medium",
  description: "Execute step <n>",
  prompt: "<the single step, with full context and the scope boundary restated>"
)
```

Continue the same worker with `SendMessage` for subsequent steps so it keeps its
context. The worker **implements only the step it was given**. It must not
improve adjacent code, rename things it was not asked to rename, or fix unrelated
bugs. If a step cannot be completed as specified, it reports back rather than
improvising.

### Step 4 — Report

Relay to the human: what was done, step by step; what was verified and how; what
was found but left alone; and anything that remains open. Subagent output is not
shown to the human — if you do not relay it, it is lost.

**Non-coding prompts** — a question, an explanation, a read-only investigation,
reading logs — do not require this structure. The moment the answer involves
writing to a file, it does.

---

## Rule 4 — READMEs are for humans and must be exhaustive

### The audience split, stated once

| Artifact | Audience | Style |
|---|---|---|
| `README.md`, any directory | **Humans** | Verbose, welcoming, heavily explained, plain language, examples, tables, troubleshooting |
| Code comments, docstrings | **Agents** | Dense, technical, failure-mode-first, no hand-holding |
| SQL, YAML, Dockerfiles, shell | **Agents** | Same as code |
| Test files | **Agents** | Same as code; the docstring states the invariant |
| Commit messages | **Agents** | Rule 2 |
| `docs/TECHNICAL_PLAN.md` | Mixed (design record) | Leave its existing voice intact |

### Every directory has a README

Every directory in this repository has a `README.md` describing what is in it.
**If you create a directory, you create its README in the same change.** If you
add a file to a directory, update that directory's README to cover it.

### What a directory README must contain

1. **Title and one-paragraph plain-language summary** — what this directory is
   for, understandable by someone who has never seen the project.
2. **Where it sits in the bigger picture** — what calls into it, what it calls
   out to, and a link up to the parent README and to
   [`docs/TECHNICAL_PLAN.md`](docs/TECHNICAL_PLAN.md).
3. **File-by-file inventory** — a table or section covering *every* file, with
   what it does and when a reader would care about it. No file left unmentioned.
4. **How it works** — the mechanism, narrated. Diagrams in fenced blocks where
   a sequence or a topology is involved.
5. **Every feature, explained** — do not assume a feature is self-evident from
   its name. Say what it does, why it exists, and what it looks like in use.
6. **How to use it** — real, runnable commands with real paths, and what correct
   output looks like.
7. **Configuration** — every environment variable, flag and setting, in a table:
   name, default, meaning, and the consequence of changing it.
8. **Gotchas and failure modes** — things that fail confusingly, with the
   symptom as the reader will actually see it (error text, exit code) and the
   fix. This section is the most valuable one; do not skip it.
9. **Related reading** — links to sibling and child READMEs and plan sections.

### Style requirements

- **Be verbose.** Err toward too much explanation. A human skimming a heading
  can skip; a human missing an explanation cannot recover it.
- **Be clear and concise *per sentence*, while being thorough overall.** Short
  sentences, plain words, no jargon without definition — but cover everything.
- Expand every acronym on first use in each README (mTLS, SDS, PID, DSN, CRD).
- Use headings, tables and short paragraphs. Assume skimming.
- State the reader's likely next action.
- Never write "see the code for details" in a README. That is the one thing the
  README exists to prevent.

---

## Quick reference for this repository

```bash
# Tests. Git's bash must precede WSL's on PATH, or tests/unit/test_fc_sh.py
# and tests/unit/test_make_ca.py fail confusingly. See tests/README.md.
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q

# Local stack (Docker Compose)
./fc.sh up && ./fc.sh verify

# Local Kubernetes (kind)
./fc.sh k8s-up && ./fc.sh k8s-verify
```

Known trap: `./fc.sh test` sources `.env` at `fc.sh:232` with `set -a`, which
exports `INGEST_ALLOW_INSECURE_IDENTITY=true` into the test process and fails
three identity tests. Run `pytest` directly, as continuous integration (CI) does.

---

## Acknowledgement

The first substantive message you send in any session touching this repository
must confirm, in one line, that these rules are loaded — for example:

> CLAUDE.md loaded: documenting for agents (R1), exhaustive commits (R2),
> orchestrator/worker with agreed scope (R3), verbose human READMEs (R4).

If you cannot comply with a rule, say which one and why, and stop.
