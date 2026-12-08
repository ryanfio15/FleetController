# `.github/workflows/` — continuous integration

One workflow file, three jobs. It runs on every push to any branch, on version
and stage tags, and on pull requests.

The design constraint is stated in the file itself: **keep it under ten minutes
or you will stop waiting for it.**

Parent: [`.github/README.md`](../README.md)

---

## Contents

| File | What it is |
|---|---|
| `ci.yml` | The whole pipeline: `test`, `manifests` and `images` |

---

## When it runs

```yaml
on:
  push:
    branches: ["**"]
    tags: ["v*", "stage-*"]
  pull_request:

concurrency:
  group: ci-${{ github.ref }}
  cancel-in-progress: true
```

The concurrency group cancels superseded runs on the same ref — once a newer
commit exists, finishing the old run tells you nothing and occupies a runner.

---

## Job 1 — `test`

Installs the development dependencies and runs the unit suite on **Python
3.12**, which matches the service `Dockerfile`s.

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -v -ra
```

### Two details that exist because of real mistakes

**It installs from `requirements-dev.txt`, not from an inline list.** This step
used to be `pip install ./libs/fc_common pytest`, which meant the dependency
list lived in two places — here and nowhere else. `requirements-dev.txt` exists
so the two cannot drift, and it pulls the service requirement files in **by
reference** rather than copying their pins.

**The pip cache key names both paths.** Without that, the key globs
`**/requirements.txt`, which does **not** match `requirements-dev.txt` — so
editing the file that actually drives the install would not rotate the cache.
Both paths are listed because `requirements-dev.txt` pulls in the service pins,
so a bump there has to rotate the key too.

### Why CI does not use `./fc.sh test`

`fc.sh` sources `.env` with `set -a` before dispatching any subcommand, which
exports `INGEST_ALLOW_INSECURE_IDENTITY=true` into the test process and fails
three tests that assert the *default* is `false`.

A green CI run alongside a red `./fc.sh test` is therefore expected rather than
contradictory. See [`tests/README.md`](../../tests/README.md).

---

## Job 2 — `manifests`

The more interesting job, because it catches a class of fault that unit tests
cannot.

### Render both overlays

```bash
cp deploy/k8s/overlays/kind/secret.env.example \
   deploy/k8s/overlays/kind/secret.env
for overlay in kind fabric; do
  kubectl kustomize --load-restrictor LoadRestrictionsNone \
    "deploy/k8s/overlays/$overlay"
done
```

This catches the whole class of mistake that shows up only at build time: **a
patch that matches nothing**, a missing file, a duplicate resource identifier.
None of those are visible by reading the YAML.

Two notes:

- The `kind` overlay needs its gitignored `secret.env` to exist, so CI supplies
  the example. **The values are irrelevant to a render.**
- `--load-restrictor LoadRestrictionsNone` is mandatory, because the base's
  ConfigMap generators read `db/`, `deploy/envoy/` and `deploy/grafana/`
  directly — one copy of every shared file. This is the same reason
  `kubectl apply -k` does not work.

### Validate the Envoy configuration with Envoy

```bash
docker run --rm \
  -v "$PWD/deploy/envoy/envoy.yaml:/etc/envoy/envoy.yaml:ro" \
  -v "$tls:/etc/envoy/tls:ro" \
  envoyproxy/envoy:v1.32-latest --mode validate -c /etc/envoy/envoy.yaml
```

**A YAML parse proves nothing here.** `--mode validate` loads the configuration
the way the real proxy does — which is how a misplaced `transport_socket` in the
first draft of that file was found. A misplaced transport socket means a
listener that **silently serves plaintext**, and a NodePort quietly serving
plaintext does not announce itself.

#### Why the certificates are copied rather than mounted in place

The step generates a throwaway certificate authority with
`./tools/certs/make-ca.sh 1`, then installs readable copies into the runner's
temporary directory.

The reason: `make-ca.sh` ends with `chmod 600` on its keys, for the sake of
developer machines. Envoy reports an unreadable key as **"Failed to load
incomplete private key"** — which reads like a malformed PEM rather than the
permission problem it is. Handing the container its own readable copy keeps the
script's correct behaviour intact without producing a misleading failure.

#### Why `openssl version` is printed

Because the failure above is indistinguishable from a genuinely bad key by its
message alone, and `openssl` differs between the runner image and a developer
laptop — `ubuntu-latest` moved to Ubuntu 26 in October 2026. The step records
what was actually generated, so a future failure can be told apart from an
environment change.

---

## Job 3 — `images`

```yaml
needs: [test, manifests]
if: github.event_name == 'push' &&
    (github.ref == 'refs/heads/main' || startsWith(github.ref, 'refs/tags/'))
```

Builds and publishes the five service images, **only** from `main` and from
tags. A container registry full of one image per feature-branch push is a
registry nobody reads.

Images are tagged `sha-<full-sha>`, which is what the FABRIC overlay's
`IMAGE_TAG` placeholder is substituted with — so a local `./fc.sh k8s-push` and
a CI publish of the same commit land on the **same name**.

> ### ⚠ New registry packages are private by default
>
> The FABRIC nodes pull **anonymously**; there are no image pull secrets in the
> manifests. Until you change each package's visibility to public, all five
> workloads sit in `ImagePullBackOff` with a 401 from `ghcr.io` — which reads
> like a mistyped tag. See
> [`deploy/fabric/README.md`](../../deploy/fabric/README.md).

---

## What CI does not cover

Worth knowing, so a green run is not over-trusted:

| Not covered | Where it is verified instead |
|---|---|
| Anything needing a live database | `test_rollup_sql.py`, skipped without `FC_TEST_DSN` |
| Anything needing a live cluster | Manually, on `kind` — see [`deploy/k8s/README.md`](../../deploy/k8s/README.md) |
| The FABRIC provisioning path | `test_fleetctl.py` covers the logic; the testbed itself has not been run against |
| Real mutual-TLS handshakes | The `kind` verification list |
| Python versions other than 3.12 | Nothing. Local work on a newer Python is a divergence. |

---

## Changing the workflow

1. Keep the whole run under ten minutes.
2. If you add a dependency, add it to `requirements-dev.txt` — **not** inline
   here. That separation is the point of the file.
3. If you add a path that drives installation, add it to the cache key too.
4. Prefer validating with the real tool over parsing. The Envoy step is the
   model.
5. When a step exists to work around a misleading error message, **say so in a
   comment** — the existing steps do, and that is why they are maintainable.
6. Follow [`CLAUDE.md`](../../CLAUDE.md) rule 1.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| CI is green but `./fc.sh test` is red | `fc.sh` exports `.env` into the test process | Expected; run `pytest` directly |
| A dependency bump does not take effect | The cache key did not rotate | Both requirement paths must be in the key |
| `kubectl kustomize` fails with a load-restriction error | The flag was omitted | `--load-restrictor LoadRestrictionsNone` |
| "Failed to load incomplete private key" | A permission problem, not a malformed PEM | Install readable copies, as the step does |
| The Envoy step fails after a runner image change | `openssl` behaviour differs | The step prints the version for exactly this reason |
| A patch silently does nothing | Only a render catches it | That is what the `manifests` job is for |
| No image was published from a branch | By design — `main` and tags only | Tag it, or push to `main` |
| FABRIC nodes cannot pull a freshly published image | The package is private by default | Make all five public |

---

## Related reading

- [`tests/README.md`](../../tests/README.md) — the suite, and the `fc.sh` trap
- [`deploy/k8s/README.md`](../../deploy/k8s/README.md) — why the load restrictor is needed
- [`deploy/envoy/README.md`](../../deploy/envoy/README.md) — the configuration validated here
- [`deploy/fabric/README.md`](../../deploy/fabric/README.md) — what consumes the published images
