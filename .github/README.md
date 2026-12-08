# `.github/` — GitHub configuration

Everything GitHub itself reads. At present that means one continuous-integration
workflow.

Parent: [repository README](../README.md)

| Directory | What it holds |
|---|---|
| [`workflows/`](workflows/README.md) | The continuous-integration pipeline |

---

## What continuous integration is for here

Three jobs, described fully in
[`workflows/README.md`](workflows/README.md):

| Job | Protects |
|---|---|
| `test` | The unit suite — about 720 tests |
| `manifests` | That both Kubernetes overlays render, and that the Envoy configuration **loads in Envoy** |
| `images` | Publishes the five service images, from `main` and tags only |

The guiding constraint is written at the top of the workflow: **keep it under
ten minutes or you will stop waiting for it.**

---

## Note for anyone comparing local runs with CI

CI runs the test suite as:

```bash
python -m pytest tests/ -v -ra
```

It does **not** go through `./fc.sh test`. That is deliberate and it matters:
`fc.sh` sources `.env` with `set -a` before dispatching, which exports
`INGEST_ALLOW_INSECURE_IDENTITY=true` into the test process and fails three
tests that assert the *default* is `false`.

So a green CI run and a red `./fc.sh test` can both be correct. Run `pytest`
directly. See [`tests/README.md`](../tests/README.md).

CI also pins **Python 3.12**, matching the service `Dockerfile`s. Local
development on a newer Python works but is a divergence from what is validated.

---

## Related reading

- [`workflows/README.md`](workflows/README.md) — every job and step, explained
- [`tests/README.md`](../tests/README.md) — the suite CI runs
- [`deploy/k8s/README.md`](../deploy/k8s/README.md) — the manifests CI renders
- [`deploy/envoy/README.md`](../deploy/envoy/README.md) — the configuration CI validates
