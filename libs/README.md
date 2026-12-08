# `libs/` — shared code

Code that more than one service needs lives here, so that there is exactly one
definition of it. At present there is a single library.

Parent: [repository README](../README.md)

| Directory | What it is |
|---|---|
| [`fc_common/`](fc_common/README.md) | The telemetry wire contract, the OBD-II metric definitions, and the shared logging setup |

---

## Why a library rather than copied files

The data format travelling between the simulator, the ingest API and the stream
processor is defined **once**, in `fc_common`, and imported by all three. If each
service carried its own copy of the model, a change in one place would
desynchronise the producer from the consumer — and the symptom would be
rejected batches or silently dropped fields rather than an obvious error.

This is the project's rule 1 from [the technical
plan](../docs/TECHNICAL_PLAN.md): one copy of anything load-bearing.

---

## How it is installed

`fc_common` is a real, installable Python package, not a directory the services
add to their import path. It is installed in **editable** mode for development,
which means a change to the library is picked up immediately without
reinstalling:

```bash
python -m pip install -r requirements-dev.txt   # includes `-e ./libs/fc_common`
```

Each service's `Dockerfile` copies `libs/fc_common/` into the image and installs
it, which is why every service image must be built with the **repository root**
as its build context rather than the service directory.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `ModuleNotFoundError: No module named 'fc_common'` | The library is not installed in the active interpreter | `python -m pip install -r requirements-dev.txt` |
| A field you added to the model is not visible to a service | The service's image was built before the change | Rebuild: `./fc.sh up --build` |
| A Docker build fails on `COPY libs/fc_common` | The build context was the service directory | Build from the repository root |

---

## Related reading

- [`fc_common/README.md`](fc_common/README.md) — the package itself
- [`services/README.md`](../services/README.md) — the consumers of this library
- [`db/migrations/README.md`](../db/migrations/README.md) — the database shape the model maps onto
