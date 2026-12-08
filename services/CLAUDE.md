# CLAUDE.md — pointer

The mandatory operating rules for this repository live in the root
[`CLAUDE.md`](../CLAUDE.md). This stub exists so that an agent which opens a
file inside `services/` without having read the root file still loads the rules.

**Read the root `CLAUDE.md` in full before modifying anything.** In summary:

1. **Document for agents.** Every change leaves behind why-focused context in
   the code itself, including the failure mode it prevents.
2. **Exhaustive commit messages.** Use the required template.
3. **Orchestrator (Opus 5.5, high effort) + worker (Opus 5.5, medium effort),
   with scope agreed with the human and frozen before implementation.**
4. **READMEs are verbose and written for humans**; code comments are written for
   agents. Every directory has a `README.md`.

This directory has its own human-facing [`README.md`](README.md).
