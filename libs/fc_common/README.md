# `libs/fc_common/` — the shared library package

This is an installable Python package called **`fc-common`**. It holds the three
things more than one service needs: the telemetry **wire contract**, the
**OBD-II metric definitions**, and the **logging setup**.

Parent: [`libs/README.md`](../README.md) · Source:
[`fc_common/`](fc_common/README.md)

---

## Contents

| File | What it is |
|---|---|
| `pyproject.toml` | Package metadata and dependencies. Declares the package name, the supported Python version, and the two runtime dependencies. |
| [`fc_common/`](fc_common/README.md) | The actual Python source — four modules. |

---

## Package metadata, explained

```toml
[project]
name = "fc-common"
version = "0.1.0"
requires-python = ">=3.11"
dependencies = [
    "pydantic>=2.7,<3",
    "pydantic-settings>=2.2,<3",
]
```

- **`requires-python = ">=3.11"`** — the services are built on Python 3.12 (which
  is what continuous integration pins, to match the service `Dockerfile`s), but
  the library itself needs nothing newer than 3.11.
- **Only two dependencies, both upper-bounded.** `pydantic` does the validation
  and `pydantic-settings` provides the environment-variable configuration that
  every service uses. The upper bounds are deliberate: a major release of
  either removes things, and "continuous integration went red on a commit that
  touched nothing" is the failure that costs the most time to diagnose.
- **No networking, no database driver.** This package is pure data definitions
  and must stay that way, because it is imported by every service including the
  simulator.

The name on disk is `fc_common` (an underscore, as Python requires) while the
distribution name is `fc-common` (a hyphen, as Python packaging prefers). Both
refer to the same thing.

---

## Installing it

For development, install in **editable** mode so that edits take effect
immediately with no reinstall step:

```bash
# The normal route — requirements-dev.txt contains `-e ./libs/fc_common`
python -m pip install -r requirements-dev.txt

# Or directly
python -m pip install -e ./libs/fc_common
```

To confirm it worked:

```bash
python -c "import fc_common; print(fc_common.__all__)"
# ['Reading', 'TelemetryBatch', 'METRICS', 'MetricSpec']
```

In container images, each service's `Dockerfile` copies this directory in and
installs it. That is why service images must be built with the **repository
root** as the build context.

---

## What the package exports

`fc_common/__init__.py` re-exports the four names that matter, so callers write
`from fc_common import TelemetryBatch` rather than reaching into submodules:

| Name | What it is |
|---|---|
| `TelemetryBatch` | The request body of `POST /v1/telemetry` — the whole wire contract |
| `Reading` | One decoded PID sample: a timestamp, a metric name, a value |
| `METRICS` | A dictionary of every metric the system understands, keyed by name |
| `MetricSpec` | The description of one metric: its PID, unit, and legal range |

The logging setup is imported from its module directly:
`from fc_common.logging import setup`.

---

## Why this package exists at all

The simulator produces batches, the ingest API validates them, and the stream
processor consumes them. All three must agree on the format exactly. If each
carried its own copy of the model, a change in one would desynchronise it from
the others — and the symptom would be rejected batches or silently dropped
fields rather than an obvious error at the point of the mistake.

Defining it once means that kind of drift is not possible.

---

## Changing the wire contract

Treat this package as the most dangerous thing in the repository to change,
because every service depends on it.

1. Change the model in `fc_common/models.py`.
2. Run the tests. `tests/unit/test_models.py` covers the contract in detail and
   is where the reasoning for every constraint is recorded.
3. Rebuild every service image: `./fc.sh up --build`. An editable install covers
   local runs, but containers hold a copy.
4. Consider the database. The contract maps onto the `readings` table; a new
   field needs a migration. See
   [`db/migrations/README.md`](../../db/migrations/README.md).
5. Consider compatibility. A simulator sending a field that a running ingest
   does not know will be rejected, because the models set `extra="forbid"`.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'fc_common'` | Not installed in the active interpreter | `python -m pip install -r requirements-dev.txt` |
| A model change has no effect in a container | The image predates the change | `./fc.sh up --build` |
| `extra fields not permitted` | A producer sent a field the model does not declare — `extra="forbid"` is intentional | Add the field to the model, or stop sending it |
| A `pip` resolution conflict mentioning pydantic | Another dependency wants pydantic 3 | The upper bound here is deliberate; resolve the other dependency |

---

## Related reading

- [`fc_common/README.md`](fc_common/README.md) — module-by-module detail
- [`services/README.md`](../../services/README.md) — who imports this
- [`tests/README.md`](../../tests/README.md) — `test_models.py` and `test_logging.py`
