# `db/` — the database schema and how it gets applied

This directory defines FleetController's entire database schema as a sequence of
numbered SQL files, plus one shell script that applies them. There is no
object-relational mapper and no migration framework: the files are plain SQL,
applied in filename order, exactly once each.

The database is **TimescaleDB**, which is PostgreSQL with a time-series
extension. Most of the schema is ordinary PostgreSQL; the time-series features
are used for the one table that grows without bound.

Parent: [repository README](../README.md) · Child:
[`migrations/`](migrations/README.md)

---

## Contents

| File | What it is |
|---|---|
| `migrate.sh` | The script that applies migrations. Runs as a one-shot service under Docker Compose and as a Kubernetes Job. |
| [`migrations/`](migrations/README.md) | The numbered SQL files themselves. |

---

## Why plain SQL and a shell script

Two reasons, both about having **one** migration path rather than two:

1. The same `migrate.sh` runs in Docker Compose and in Kubernetes. If the local
   path and the cluster path used different tooling, "it worked locally" would
   stop being evidence of anything.
2. Time-series features — hypertables, compression policies, continuous
   aggregates — are not well represented by migration frameworks. Writing them
   as SQL means the file says exactly what will be executed.

---

## How `migrate.sh` works

```
1. Wait for the database to accept connections (up to 60 attempts, 1 s apart).
2. Create a bookkeeping table if it does not exist.
3. For each file in migrations/*.sql, in filename order:
     - if its name is already recorded as applied, skip it;
     - otherwise apply it with ON_ERROR_STOP=1, then record it.
4. Give each least-privilege database role its password:
     - ask the database whether the role exists yet;
     - if it does not exist, skip it quietly (migration 004 creates the
       roles, so an absent role just means 004 has not run);
     - if it exists and a password was supplied, set it;
     - if it exists and NO password was supplied, report it and remember it.
5. Exit 0 — unless step 4 found a role with no password, in which case exit
   non-zero after trying all of them, so one run tells you about every one.
   Any SQL error also exits non-zero and stops the whole run.
```

A note on step 4. The three application roles (`fleet_writer`, `fleet_api` and
`grafana_ro`) are created by migration 004 with no password at all. A migration
file is committed to version control, so it cannot contain a password. The
passwords therefore arrive as environment variables and are applied here, at
bring-up.

Key properties:

- **Idempotent.** Running it twice applies nothing the second time. This is why
  it can be a Compose service that runs on every `up`.
- **Fails loudly.** `ON_ERROR_STOP=1` means a mistake halts the migration rather
  than leaving the schema half-applied with a zero exit code.
- **Will not claim success while a role is unusable.** If a role exists but no
  password was supplied for it, the script says so by name and the run fails.
  This matters more than it sounds. A migration that reports success while
  leaving a role nobody can log in as is worse than one that simply fails: the
  services that need that role then break somewhere else entirely, and the one
  place you would look for the cause — the migration's own output — tells you
  everything went fine. The script used to behave that way. It no longer does.
- **Reports every problem in one run.** If two roles are missing passwords, you
  are told about both the first time. You do not fix one, re-run, and discover
  the next.
- **Ordered by filename.** The numeric prefixes are load-bearing. A new
  migration must sort after every existing one.
- **Waits, rather than assuming.** The 60-second readiness loop exists because
  the database container is usually still starting when the migration service
  launches.

### Required environment

| Variable | Required | Meaning |
|---|---|---|
| `POSTGRES_USER` | yes | Superuser to connect as |
| `POSTGRES_PASSWORD` | yes | That user's password |
| `POSTGRES_DB` | yes | Database to apply migrations to |
| `PGHOST` | no, defaults to `timescaledb` | Database host |
| `FLEET_WRITER_PASSWORD` | see below | Password to set on the `fleet_writer` role, which the stream processor uses |
| `GRAFANA_RO_PASSWORD` | see below | Password to set on the `grafana_ro` role, which the Grafana dashboards use |
| `FLEET_API_PASSWORD` | see below, and only in Kubernetes | Password to set on the `fleet_api` role, which the fleet API uses in the cluster |

The first three variables use shell parameter expansion that aborts if unset,
so a missing password is an immediate, named failure rather than a confusing
authentication error later.

**Why the three role passwords say "see below" instead of yes or no.** Whether
they are required depends on how far the migrations have got:

- **Before migration 004 has run**, the roles do not exist. The script skips any
  role it cannot find, so leaving these variables unset is harmless. This is
  what a brand-new, empty database looks like on its very first run.
- **Once migration 004 has run**, the roles do exist, and from that point a
  missing value is a failure. The run stops and names the role.

In practice this means: set them. The only time they can be absent is the first
moment of a fresh database, and the same `up` that creates the roles will want
them immediately afterwards.

**`FLEET_API_PASSWORD` is set in Kubernetes but not under Docker Compose, and
that is deliberate.** In the cluster, the fleet API service connects as the
restricted `fleet_api` role, so it needs that role's password. Under Compose it
connects as the database superuser instead, so there is no `fleet_api` password
for it to use and the variable is not needed. This is why the local `.env` file
needs five database keys while the cluster's `secret.env` needs six. It is a
real difference between the two environments, not an oversight in either file.

---

## Running migrations

Normally you never run this by hand — `./fc.sh up` runs it for you, and the
Kubernetes path runs it as a Job before the application starts.

```bash
# Locally, as part of bringing the stack up
./fc.sh up

# Re-run by hand against the Compose database
docker compose -f deploy/compose/docker-compose.yml run --rm migrate

# In Kubernetes
kubectl -n fleet logs job/migrate
```

### Starting over

Migrations are never rolled back; there are no `down` scripts. To reset:

```bash
./fc.sh nuke      # deletes the volumes, then next `up` re-applies everything
```

This is a deliberate choice. Reversible migrations are a significant amount of
code that is almost never exercised correctly, and the project's data is
reproducible from the simulator in minutes.

---

## The schema in outline

Full detail is in [`migrations/README.md`](migrations/README.md); this is the
shape.

| Table | What it holds | Growth |
|---|---|---|
| `vehicles` | One row per car: its ID, its owner, its fleet, a label, and its certificate fingerprint | Bounded — 50 rows today |
| `readings` | Every sampled metric value. A **hypertable**, partitioned by time | Unbounded — about 43 M rows/day at 50 cars |
| `alerts` | Open and closed warnings, one row per episode | Slow |
| `dtc_events` | Trouble-code episodes, with open and close timestamps | Slow |
| `trips` | Derived journeys, with start, end, distance and summary statistics | Slow |
| `rollup_state` | A per-vehicle watermark recording how far the SQL rollups have progressed | Bounded |

### Why `readings` is narrow

The table stores `(vehicle_id, ts, metric, value)` — one row per *metric*, not
one row per sample with a column per metric. Two reasons:

1. Different vehicles support different sets of PIDs. A column-per-metric table
   would be mostly nulls and would need a schema change whenever a new PID was
   added.
2. Narrow rows compress dramatically better when segmented by
   `(vehicle_id, metric)`, because consecutive values of the same metric for the
   same car are highly similar.

### The least-privilege roles

Migration 004 creates four login roles so that no service connects as the table
owner:

| Role | Used by | Privileges |
|---|---|---|
| `fleet_writer` | `stream-processor` | `SELECT` on `vehicles`; `SELECT, INSERT` on `readings`; `SELECT, INSERT, UPDATE` on `trips`, `alerts`, `dtc_events` and `rollup_state`, plus the two sequences |
| `fleet_api` | `fleet-api` | `SELECT` on five named tables, plus `UPDATE` on `alerts` for the one acknowledgement endpoint |
| `grafana_ro` | Grafana | `pg_read_all_data` |
| `fleet_exporter` | The metrics exporter | `pg_monitor` only — no table access and **no password** |

The point is blast radius: a compromised read path cannot write, and the
exporter cannot read data at all.

Two of these deserve explanation because they look wrong at first glance:

- **`grafana_ro` holds `pg_read_all_data`, not a narrow grant.** This is a
  deliberate trade. Continuous aggregates are backed by internal materialisation
  hypertables, and a per-table grant on the view would miss them, so dashboards
  would break in a way that is hard to diagnose. The constraint on Grafana is
  therefore enforced in the *dashboard SQL* instead: every panel carries an
  owner predicate, and a test asserts that no panel queries the raw `readings`
  hypertable at all.
- **Default privileges are altered, not just table privileges granted.** A
  table-level `GRANT` applies only to tables that exist at the time. Without
  `ALTER DEFAULT PRIVILEGES`, the next migration to add a table would silently
  leave the writer unable to use it — the kind of fault that surfaces six months
  later.

---

## Retention and compression — not optional

At 50 vehicles sampling 10 metrics at 1 Hz, the system writes roughly **43
million rows per day**, about 3–4 GB. The Kubernetes storage claim is 20 GiB.
Without policies the database fills in under a week.

Migration 004 therefore adds:

- **Compression** on `readings` chunks older than a threshold, segmented by
  `(vehicle_id, metric)`.
- **Retention** that drops raw chunks after a bounded window.
- **Continuous aggregates** that pre-compute per-minute summaries, so dashboards
  and the read API query a small rollup rather than the raw hypertable.

Grafana queries a scoped view and is explicitly forbidden — by test — from
querying the raw `readings` hypertable.

---

## The 50-vehicle cap

`db/migrations/003_vehicle_ids_ordinal.sql` seeds exactly 50 rows,
`sim-car-0` through `sim-car-49`. `readings` has a foreign key to `vehicles`,
so a reading from `sim-car-50` has nothing to point at.

This is why `./fc.sh scale 55` is **refused**, and why setting
`SIM_MAX_VEHICLES=60` does not lift the cap. The failure it prevents is nasty:
ingest would accept the batch with `202`, and the consumer would then discard it
on a foreign-key violation — silent total data loss behind a success code. The
guard reads the limit out of the seed migration rather than hardcoding a fourth
copy of the number 50.

To genuinely raise the fleet size, add a migration that seeds more vehicles.

---

## Writing a new migration

1. Name it with the next number: `005_<short_description>.sql`.
2. Write a header comment explaining **why** the migration exists, what failure
   it prevents, and which findings or plan sections it closes. Code comments in
   this repository are written for agents — be specific and technical.
3. Make it idempotent where cheap (`IF NOT EXISTS`, `ON CONFLICT DO NOTHING`).
4. Never edit an already-applied migration. The bookkeeping table records
   filenames, so an edit is simply never re-applied, and environments silently
   diverge.
5. Update [`migrations/README.md`](migrations/README.md) to cover the new file.
6. Run `./fc.sh nuke && ./fc.sh up` to prove it applies from scratch, then
   `./fc.sh up` again to prove it is skipped the second time.

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| `migrate: database never became ready` | The database did not accept connections within 60 seconds | Check the database container's logs; on a slow first start, re-run |
| `POSTGRES_PASSWORD: parameter null or not set` | A required variable is missing | Ensure `.env` exists; `./fc.sh` copies `.env.example` on first run |
| A migration you edited is not taking effect | Already recorded as applied | Add a new migration, or `./fc.sh nuke` |
| `relation "readings" does not exist` from the consumer | The migration Job has not finished | This is retried, not fatal, by design. Check `kubectl -n fleet logs job/migrate` |
| `foreign key violation` on insert | A reading arrived for a vehicle with no row — usually a fleet scaled past 50 | Keep the fleet at or below 50, or seed more vehicles |
| Disk filling rapidly | Retention or compression policies did not apply | Verify migration 004 ran; check `timescaledb_information.jobs` |
| `migrate: FAILED -- these roles exist with no password: ...` | The roles exist, but the file holding their passwords does not have a value for them | Add the named keys and run again. Locally: add them to `.env`, copying the lines from `.env.example`, then `./fc.sh up`. In the cluster: add them to `deploy/k8s/overlays/kind/secret.env`, copying the lines from `secret.env.example`, then `./fc.sh k8s-apply`. The message names every role that is missing one, so you can fix them all at once |
| `missing or empty required key(s): ...` from `./fc.sh up` or `./fc.sh k8s-apply` | Not the migration at all — this is an earlier check. The environment file is missing one or more keys, so the command refuses to start before anything is built or applied | Copy the missing lines from the matching example file: `.env` from `.env.example`, or `deploy/k8s/overlays/kind/secret.env` from `secret.env.example`. Note that an empty value (`FLEET_WRITER_PASSWORD=`) and a commented-out line (`#FLEET_WRITER_PASSWORD=...`) both count as missing |
| Four pods stuck in `CreateContainerConfigError` with `couldn't find key FLEET_WRITER_PASSWORD in Secret fleet/fleet-db-<hash>`, **while `kubectl -n fleet get jobs` shows `migrate` as `Completed`** | Three keys are absent from `secret.env`. The pods that need them are never allowed to start. The `Completed` is the misleading part, and it is the reason this was hard to diagnose: the migration used to report success in exactly this situation | Add `FLEET_WRITER_PASSWORD`, `FLEET_API_PASSWORD` and `GRAFANA_RO_PASSWORD` to `deploy/k8s/overlays/kind/secret.env` and re-apply. If you are seeing `Completed` next to broken pods, you are looking at a deployment from before this was fixed — the Job now reports `Failed` instead, and `kubectl -n fleet logs job/migrate` names the roles |

---

## Related reading

- [`migrations/README.md`](migrations/README.md) — every migration, explained
- [`services/stream-processor/README.md`](../services/stream-processor/README.md) — the only writer
- [`services/fleet-api/README.md`](../services/fleet-api/README.md) — the only reader
- [`deploy/k8s/base/README.md`](../deploy/k8s/base/README.md) — the migration Job and the database StatefulSet
- [`docs/TECHNICAL_PLAN.md`](../docs/TECHNICAL_PLAN.md) §5.2 — schema rationale
