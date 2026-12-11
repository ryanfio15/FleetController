# `tests/` — the test suite

About 720 tests covering the services, the shared contract, the shell scripts,
the SQL, the Kubernetes manifests, the Envoy configuration, the Grafana
dashboards and the FABRIC provisioning tool.

They run in a few seconds and need no database, no cluster and no network.

Parent: [repository README](../README.md) · Source:
[`unit/`](unit/README.md)

---

## Running them

```bash
python -m pip install -r requirements-dev.txt
python -m pytest tests/ -q
```

Expect roughly:

```
721 passed, 3 skipped
```

### On Windows, put Git's bash first

```powershell
$env:PATH = 'C:\Program Files\Git\usr\bin;' + $env:PATH
.\.venv\Scripts\python.exe -m pytest tests\ -q
```

Two test files shell out to `bash`, resolved with `shutil.which("bash")`. In many
Windows shells that finds `C:\WINDOWS\system32\bash.EXE` — the **WSL** launcher
— which cannot run these scripts. You get around 40 failures whose output has a
null byte between every character (UTF-16, which WSL emits) plus
`Bash/Service/E_UNEXPECTED`. Those are not assertion failures; they are WSL
never starting.

The same cause affects `test_key_check_catches_the_crlf_mangling`, which picks
up `C:\WINDOWS\System32\OpenSSH\ssh-keygen.exe`. Windows' OpenSSH tolerates
CRLF private keys where Git's does not, so the test's premise fails.

> ### ⚠ Prefer `python -m pytest` over `./fc.sh test`
>
> `fc.sh` sources `.env` with `set -a` at line 232, **before dispatching any
> subcommand**. `.env` contains `INGEST_ALLOW_INSECURE_IDENTITY=true` for the
> Compose path, which then leaks into the test process and fails three tests
> that assert the *default* is `false`.
>
> This is not local configuration drift: `.env.example` carries the same value
> and `fc.sh` copies it on first run, so `./fc.sh test` fails this way on any
> fresh clone. Continuous integration runs `python -m pytest tests/ -v -ra`
> directly, which is why it stays green.

### Useful invocations

```bash
python -m pytest tests/ -v                      # name every test
python -m pytest tests/unit/test_models.py -v   # one file
python -m pytest tests/ -k identity             # by name
python -m pytest tests/ -q -x                   # stop at the first failure
python -m pytest tests/ -ra                     # explain the skips
```

---

## What the three skips are

Deliberate, and they stay skipped until an integration environment exists:

| Test | Skipped because |
|---|---|
| `test_rollup_sql.py` | Needs a real TimescaleDB. Gated on `FC_TEST_DSN` pointing at a throwaway instance. |
| `test_fleetctl.py::test_installer_retry_loop_semantics` | Needs a POSIX shell on `PATH` |
| `test_k8s_security.py::test_fleet_api_is_granted_every_relation_it_reads` | The read path does not query the continuous aggregates yet |

`requirements-dev.txt` deliberately **omits** `psycopg`. Installing it would
change `test_rollup_sql.py`'s skip reason from "no driver" to "`FC_TEST_DSN` is
not set" without making a single test execute, in exchange for a heavy binary
wheel in every run.

A skipped test is not a passing one — the file records which dependencies exist
specifically so that tests exercising a service's package **run** rather than
silently skip.

---

## What is actually tested

This suite is unusual in what it covers, and it is worth knowing why.

| Area | Files | What is asserted |
|---|---|---|
| The wire contract | `test_models.py` | Every validation rule, including the ones that prevent protocol injection |
| Device identity | `test_identity.py`, `test_settings.py` | Identity comes from the certificate; the insecure flag fails closed |
| The API contract | `test_ingest_contract.py` | Every status code, **and the order the checks run in** |
| The read path | `test_fleet_scope.py`, `test_fleet_api_hardening.py` | Owner scoping is in SQL on every statement; 404 not 403; query bounds |
| Consumer correctness | `test_processor_ack.py` | Which errors are retried, which are dead-lettered, and the ordering between the two |
| The SQL rollups | `test_rollup_statements.py` | Every statement is time-bounded; the watermark only moves forward |
| The simulator | `test_sim_forwarder.py`, `test_sim_identity.py` | Retry semantics, buffer ordering, and the identity lease |
| **The Envoy config** | `test_envoy_config.py` | Mutual TLS is actually required; the admin interface is unreachable; the limits are consistent |
| **The Kubernetes manifests** | `test_k8s_security.py`, `test_data_tier_placement.py` | Every workload is hardened or explicitly deferred; node placement is sane |
| **Monitoring** | `test_monitoring.py` | Every metric an alert names is one a service exports |
| **Grafana dashboards** | `test_grafana_hardening.py` | Every panel carries an owner predicate; none queries raw readings |
| **Shell scripts** | `test_fc_sh.py`, `test_migrate_sh.py`, `test_make_ca.py` | The guards in `fc.sh` and the certificate script actually guard; and the database migration script refuses to report success when a role password is missing |
| **FABRIC provisioning** | `test_fleetctl.py` | Around 200 tests: leases, teardown safety, secret scrubbing, SSH quoting |
| Logging | `test_logging.py` | A disabled access log stays disabled; calling setup twice is safe |

### Why configuration is tested, not just code

Most of the project's failure modes are in configuration, not in Python. A
manifest that quietly drops a security context, a dashboard panel that loses its
owner predicate, an Envoy listener that stops requiring a client certificate —
none of these produce an error. They produce a working system that is no longer
doing what you believe it is doing.

So the tests parse the YAML and JSON and assert the properties directly. The
most valuable example: `test_k8s_security.py` asserts that **every** workload in
the render is either hardened to the full standard or named explicitly as
deferred with a reason. The original defect was not that particular pod specs
were missing fields — it was that **nothing asserted anything**, so the next
workload could arrive unhardened and nobody would know.

---

## Layout

```
tests/
  unit/
    conftest.py           import_service(), which loads a service's app package
    processor_stubs.py     shared fakes for the consumer tests
    test_*.py              21 test modules
```

There is no `tests/integration/` yet. The tests that will live there are
currently the skipped ones.

See [`unit/README.md`](unit/README.md) for a file-by-file account.

---

## Continuous integration

`.github/workflows/ci.yml` has three jobs:

| Job | What it does |
|---|---|
| `test` | Installs `requirements-dev.txt` and runs `python -m pytest tests/ -v -ra` on Python 3.12 |
| `manifests` | Renders both kustomize overlays and validates the Envoy configuration **with Envoy itself** |
| `images` | Builds and publishes the five service images |

Python 3.12 matches the service `Dockerfile`s. Local development on a newer
Python works, but is a divergence from what CI validates.

See [`.github/workflows/README.md`](../.github/workflows/README.md).

---

## Writing a test

1. **Put it in the file that owns the subject.** The modules are organised by
   what they protect, not by the kind of test they are.
2. **The docstring states the invariant**, and where there was a real defect,
   says what it was. These docstrings are written **for agents** — be technical.
   The suite's existing docstrings are the house style: they name the finding
   ID, the symptom, and why a weaker assertion would have passed.
3. **Assert the mechanism, not just the outcome.** The clearest example in the
   suite: a test that only checked for a non-200 response would pass against an
   Envoy listener with `require_client_certificate: false`. The test asserts the
   **handshake** fails.
4. **Avoid adding a dependency.** If a test needs a database, gate it on an
   environment variable and let it skip, as `test_rollup_sql.py` does.
5. Follow [`CLAUDE.md`](../CLAUDE.md) rule 1.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'fc_common'` | Dependencies not installed | `python -m pip install -r requirements-dev.txt` |
| About 40 failures with null bytes between characters | WSL's `bash` was selected | Put Git's `usr/bin` first on `PATH` |
| Three identity tests fail under `./fc.sh test` | `fc.sh` exported `.env` into the process | Run `pytest` directly |
| A CRLF key test fails | Windows' `ssh-keygen` tolerates CRLF | Put Git's `usr/bin` first |
| Phantom failures that vanish on a second run | Stale `__pycache__` from a different interpreter | `find . -name __pycache__ -prune -exec rm -rf {} +` |
| `test_rollup_sql.py` skips | By design — it needs a real database | Set `FC_TEST_DSN` and install `psycopg` |
| A manifest test fails after you add a workload | Working as intended — the workload is unhardened or not declared | Harden it, or add it to the deferred set with a reason |
| A monitoring test fails after renaming a metric | Working as intended | Update the alert and the dashboard together |

---

## Related reading

- [`unit/README.md`](unit/README.md) — every test module, explained
- [`.github/workflows/README.md`](../.github/workflows/README.md) — how CI runs these
- [`CLAUDE.md`](../CLAUDE.md) — the documentation rules these docstrings follow
- Each service's README — the behaviour being asserted
