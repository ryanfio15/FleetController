# `tests/unit/` — the test modules

Twenty-one test modules plus two support files. Every module is named for what
it protects rather than for the kind of test it contains.

Parent: [`tests/README.md`](../README.md)

---

## Support files

| File | What it does |
|---|---|
| `conftest.py` | Provides `import_service(service, module)`, which imports a service's `app` package by temporarily putting that service's directory on the import path, then restores the path and the module cache afterwards. This is how a test can import `ingest-api`'s `app.main` and `fleet-api`'s `app.main` in the same session without them colliding. |
| `processor_stubs.py` | Shared fakes for the consumer tests — a stub NATS connection, stub messages, stub database errors with real PostgreSQL error codes |

`import_service` matters because all five services use the package name `app`.
Without the save-and-restore, the second import in a session would return the
first service's modules.

---

## The modules

Ordered roughly by what they protect, largest first within each group.

### The provisioning tool

| File | Lines | Tests |
|---|---|---|
| `test_fleetctl.py` | 3,761 | 219 |

The largest module in the repository, covering
[`deploy/fabric/fleetctl.py`](../../deploy/fabric/README.md). Grouped by concern:

| Area | Examples of what is asserted |
|---|---|
| Import hygiene | Importing the tool does **not** import `fablib`, so `--help` works without the heavy dependency |
| Leases | 14 days is requested explicitly; `renew` refuses to shorten without `--force`; FABRIC's date formats all parse |
| Teardown safety | A failed stage does not delete a slice it did not create; an interrupt never reports a slice as deleted; an unsubmitted slice is reported as unconfirmed rather than live |
| Duplicate slices | Creating is refused while a same-named slice is closing; duplicates after a create are reported loudly |
| Secret handling | Join tokens and generated passwords are scrubbed from every later message, including values coming back from a node; a password is registered **before** it can reach an argument list; three role passwords are all different; the exporter gets none |
| Existing secrets | A complete one is left alone; an old one is completed without touching the superuser password; an unreadable one is not patched blind |
| Timeouts | **Every** `subprocess.run` in the file passes a timeout — with a guard test proving the checker catches a bare call, and another proving prose mentions are not miscounted |
| File permissions | Private files are created `0600`; a failing write surfaces its own error rather than `EBADF`; a failing `fdopen` still closes the descriptor |
| Overlay rendering | All three placeholders are substituted; a missing one is fatal; a malformed address or subnet is fatal |
| Rollout waiting | Every workload is waited for; a crash-looping pod is distinguished from one still starting; each terminal image-pull reason is detected; completed Job pods do not count as stuck |
| SSH configuration | Each hop gets its own identity file; no `ProxyJump` command line is quoted; IPv6 hops are bracketed; Windows nested arguments go unquoted; splicing is idempotent and preserves everything outside its markers |
| Key checking | A CRLF-mangled key is rejected; the public half is rejected; an encrypted key does not hang; fingerprints match OpenSSH's |

### Configuration and manifests

| File | Lines | Tests | Protects |
|---|---|---|---|
| `test_monitoring.py` | 988 | 29 | Prometheus scrape configuration and alert rules |
| `test_k8s_security.py` | 1120 | 29 | The security posture of every Kubernetes workload, plus the structural validity a Job or CronJob pod template needs to be accepted at all |
| `test_data_tier_placement.py` | 846 | 21 | Node placement, the NATS configuration, backup deadlines, database roles |
| `test_grafana_hardening.py` | 568 | 18 | Dashboard queries and Grafana's own settings |
| `test_envoy_config.py` | 407 | 23 | The mutual-TLS listener, the admin interface, the protective limits |

These are the unusual ones, and the reason the suite exists in this shape: most
of the project's failure modes are in **configuration**, and a broken
configuration produces a working system that is no longer doing what you believe
it is doing.

The single most valuable assertion in the suite is in `test_k8s_security.py`:
**every workload in the render is either hardened to the full standard or named
explicitly as deferred, with a reason.** The original defect was not that
particular pod specs lacked fields — it was that nothing asserted anything, so
the next workload could arrive unhardened silently.

`test_envoy_config.py` carries the other instructive one: it asserts an
anonymous client fails **at the handshake**, not merely that it receives a
non-200. A test checking only for a non-200 would pass against a listener with
`require_client_certificate: false`.

### Services

| File | Lines | Tests | Protects |
|---|---|---|---|
| `test_fleet_api_hardening.py` | 900 | 37 | The read path: pool sizing, timeouts, response counting, interval construction, both nginx configurations |
| `test_ingest_contract.py` | 740 | 29 | The write path: every status code and the order the checks run in |
| `test_sim_forwarder.py` | 665 | 27 | The simulator's retry ladder, buffer ordering and batch identity |
| `test_sim_identity.py` | 441 | 24 | The identity lease: exclusivity, reclaim, theft detection |
| `test_processor_ack.py` | 353 | 16 | Which database errors are retried and which are dead-lettered |
| `test_fleet_scope.py` | 322 | 16 | Owner scoping: the predicate on every statement, and query bounds |
| `test_rollup_statements.py` | 273 | 15 | Every rollup statement is time-bounded; the watermark only moves forward |
| `test_models.py` | 255 | 18 | The wire contract, including the protocol-injection guards |
| `test_logging.py` | 153 | 5 | A disabled access log stays disabled; calling setup twice is safe |
| `test_identity.py` | 42 | 4 | Parsing the certificate header |
| `test_settings.py` | 47 | 3 | The two identity escape hatches default to the safe value |

### Shell scripts

| File | Lines | Tests | Protects |
|---|---|---|---|
| `test_fc_sh.py` | 537 | 42 | `fc.sh`'s exit-criterion check, its argument guards, and the env-file preflight that stops a stack starting without its database role passwords |
| `test_migrate_sh.py` | 435 | 9 | `db/migrate.sh`'s role passwords: a role that does not exist yet is skipped, but a role that exists with no password supplied now fails the migration |
| `test_make_ca.py` | 134 | 5 | The certificate script's argument guard and file permissions |

`test_fc_sh.py` and `test_make_ca.py` shell out to `bash`, resolved with
`shutil.which("bash")`. **On Windows, put Git's `usr/bin` first on `PATH`** —
otherwise WSL's launcher is selected and these two files produce around 40
confusing failures. See [`tests/README.md`](../README.md).

Note that both files **skip** when `bash` is absent, but do **not** guard
against the *wrong* `bash` being present. That is a known rough edge.

### How `test_migrate_sh.py` tests a database script without a database

`db/migrate.sh` normally talks to PostgreSQL. A test that needed a real database
running would be a test that *skips* on most machines, and a skipped test proves
nothing — so this module fakes the database instead.

It works like this:

1. The script is copied into a temporary directory, and the copy is what runs.
   The test checks the copy is byte-for-byte identical to the original first, so
   it really is testing the script that ships. Nothing the script does can reach
   a real database or your own `.env` file.
2. Two tiny fake programs, named `psql` and `pg_isready`, are written into
   another temporary directory, and that directory is placed first on `PATH`.
   The script looks programs up on `PATH`, so it finds the fakes.
3. The fake `psql` answers only two questions: *does this role exist?* (the test
   decides, through an environment variable) and *was a password actually set?*
   (it writes a line to a log file the test then reads). It understands nothing
   else about SQL, on purpose.

That is enough to prove the behaviour that matters, which is pure decision
logic: which branch the script takes, what it prints, and whether it exits with
success or failure.

The module runs the script with `sh`, not `bash`, because `db/migrate.sh`
declares `#!/usr/bin/env sh` and is launched with `sh` in both Docker Compose
and Kubernetes. Running it with `bash` here would let a bash-only piece of
syntax pass the tests and then break inside the container, which is the single
most likely mistake for a future change to make.

**If you extend the fake `psql`, say what you added and why in a comment.** It
deliberately models almost nothing. Widening it quietly would make these tests
look stronger than they are.

### Needs a database

| File | Lines | Tests | Status |
|---|---|---|---|
| `test_rollup_sql.py` | 474 | 17 | **Skipped** unless `FC_TEST_DSN` points at a throwaway TimescaleDB |

It executes the rollup SQL for real. `requirements-dev.txt` deliberately omits
`psycopg` so that the skip reason stays "no driver" rather than becoming
"`FC_TEST_DSN` is not set" — which would be equally skipped, in exchange for a
heavy binary wheel in every run.

---

## The docstring convention

Test docstrings in this suite are written **for agents**, and they carry more
than a description. The house style states:

1. **The invariant** the test protects.
2. **The defect**, where there was one — often with its finding ID (`A-203`,
   `B-206`, `B-214`).
3. **Why a weaker assertion would have passed**, which is the part most worth
   recording.

A representative example, from `test_settings.py`:

> `INGEST_ALLOW_INSECURE_IDENTITY=true` makes ingest trust the `vehicle_id` in a
> request's own body when no client certificate is present. It is a documented
> Stage 0 tradeoff that Phase 2 removes, and Compose sets it deliberately — but
> the *default* has to be False, so that a manifest which forgets to mention it,
> or a new environment nobody has written yet, fails closed rather than open.

Keep that style. A test whose docstring says only "tests the settings" has lost
the information that made it worth writing.

---

## Adding a test

1. Put it in the module that owns the subject.
2. Write the docstring to the convention above.
3. **Assert the mechanism, not just the outcome.**
4. Do not add a dependency. If you need one, gate the test on an environment
   variable and let it skip.
5. Run the file, then the suite:
   ```bash
   python -m pytest tests/unit/test_<name>.py -v
   python -m pytest tests/ -q
   ```
6. Follow [`CLAUDE.md`](../../CLAUDE.md) rule 1.

### Adding a test module

Name it `test_<subject>.py`, where the subject is what it protects. If it needs
to import a service's package, use `import_service` from `conftest.py` rather
than manipulating the import path yourself — the save-and-restore is what keeps
five `app` packages from colliding.

Update this README with the new module.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| Importing two services' `app` packages collides | The import path was manipulated directly | Use `import_service` |
| A test passes alone and fails in the suite | Module-level state leaked, or `import_service`'s restore was bypassed | Check for global mutation |
| About 40 failures from the two shell modules | WSL's `bash` was selected | Put Git's `usr/bin` first on `PATH` |
| `test_rollup_sql.py` skips | By design | Set `FC_TEST_DSN`, install `psycopg` |
| Phantom failures that clear on a re-run | Stale `__pycache__` | Delete the `__pycache__` directories |
| A manifest test fails after adding a workload | Working as intended | Harden it, or declare it deferred with a reason |
| A monitoring test fails after a metric rename | Working as intended | Update the alert and dashboard together |

---

## Related reading

- [`tests/README.md`](../README.md) — running the suite, the skips, the Windows note
- Each service's `app/README.md` — the behaviour being asserted
- [`deploy/k8s/base/README.md`](../../deploy/k8s/base/README.md) — the posture the manifest tests enforce
- [`deploy/fabric/README.md`](../../deploy/fabric/README.md) — the tool `test_fleetctl.py` covers
