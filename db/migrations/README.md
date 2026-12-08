# `db/migrations/` — the schema, one numbered file at a time

Every table, index, policy and role in FleetController is created by one of the
SQL files in this directory. They are applied in filename order, exactly once
each, by [`../migrate.sh`](../README.md). There are no rollback scripts and no
migration framework — these files are plain PostgreSQL and TimescaleDB SQL.

Parent: [`db/README.md`](../README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §5.2

---

## The files

| File | What it does |
|---|---|
| `001_init.sql` | The core schema: `vehicles`, `readings` (as a hypertable), `trips`, `alerts`, `dtc_events`, and their indexes |
| `002_seed_vehicles.sql` | Seeds the original three demonstration cars with zero-padded IDs, plus headroom |
| `003_vehicle_ids_ordinal.sql` | Re-seeds the fleet with **unpadded, zero-based** IDs so that the vehicle ID equals the Kubernetes pod name |
| `004_retention_rollup_state_and_roles.sql` | Compression, retention, two continuous aggregates, the rollup watermark table, and four least-privilege login roles |

---

## `001_init.sql` — the core schema

### `vehicles`

One row per car. Bounded in size.

| Column | Meaning |
|---|---|
| `vehicle_id` | Primary key. **Equals the client certificate's Common Name.** |
| `owner_id` | A UUID; eventually the Keycloak subject identifier |
| `fleet_id` | Which fleet the car belongs to |
| `label` | Human-readable name |
| `cert_fp` | SHA-256 fingerprint of the issued certificate |
| `revoked_at` | Set when a certificate is revoked; drives the denylist |

A partial index on `cert_fp` supports the revocation lookup.

### `readings` — the hypertable

This is the table that grows without bound, and the only one that uses
TimescaleDB features. It is created as a normal table and then converted with
`create_hypertable('readings', 'ts', ...)`, which transparently partitions it
into time-based chunks.

It stores **one row per metric**, not one row per sample:

```
(vehicle_id, ts, metric, value)
```

Two reasons for that narrow shape, both load-bearing:

1. **Different vehicles support different PID sets.** A column-per-metric table
   would be mostly nulls and would need a schema change for every new PID.
2. **Narrow rows compress far better** when segmented by
   `(vehicle_id, metric)`, because consecutive values of one metric for one car
   are highly similar. At 43 million rows a day that difference decides whether
   the storage claim holds.

Two indexes matter:

- `readings_pk`, a **unique** index on `(vehicle_id, ts, metric)`. This is what
  makes the whole pipeline safe to retry: the message buffer delivers
  at-least-once, and this index turns that into effectively-once storage. A
  duplicate insert conflicts instead of producing a second row.
- `readings_vehicle_ts`, supporting the common "recent data for one car" query.

### `trips`

Derived journeys — start, end, distance, summary statistics. Written by the SQL
rollup, not by the consumer directly.

### `alerts`

One row per alert *episode*, with `opened_at` and `closed_at`.

The important object here is `alerts_one_open`, a **unique partial index** that
permits only one open alert per `(vehicle_id, kind)`. That invariant is what the
escalation logic relies on: when a warning becomes critical, the processor
updates the open row in place rather than inserting a second one. Severity is
deliberately *not* part of the index — adding it would allow an open warning and
an open critical for the same condition simultaneously, which is exactly the
duplicate the index exists to prevent.

### `dtc_events`

Trouble-code episodes, with open and close timestamps. Migration 004 adds a
unique partial index so that one code can only be open once per vehicle.

---

## `002_seed_vehicles.sql` — the first seed

Creates the three cars from the original project outline, with zero-padded IDs
(`sim-car-01`), and headroom up to 50. Owners alternate between two UUIDs so
that the "one owner cannot see another owner's car" test has something to assert
against as soon as the read API exists.

`readings` has a foreign key to `vehicles`, so rows must exist before any
reading can be stored. That is the only reason this seed exists; it will be
replaced by real device provisioning when the read API gains
`POST /api/v1/devices`.

**This migration is superseded by 003** but is not deleted — editing or removing
an applied migration would leave environments silently diverged.

---

## `003_vehicle_ids_ordinal.sql` — why the IDs changed

This re-seeds the fleet as `sim-car-0` … `sim-car-49`: **unpadded and
zero-based**. The reason is the Kubernetes deployment.

In Kubernetes the simulator is a StatefulSet named `sim-car`, which produces
pods named `sim-car-0`, `sim-car-1`, and so on. Making the vehicle ID equal the
pod name exactly collapses four identifiers into one:

```
pod name == hostname == certificate CN == vehicle_id
```

That identity is what lets the StatefulSet inject a vehicle's identity with a
plain field reference to `metadata.name`, and lets the certificate CSI driver
template each pod's certificate Common Name from `${POD_NAME}`. The zero-padded
`sim-car-01` would have required a translation step in both places — and a
translation step is a place where two systems can disagree.

**This file also sets the fleet ceiling.** It seeds exactly 50 rows via
`generate_series(0, 49)`. `fc.sh` reads that number out of this file rather than
hardcoding a fourth copy of it, which is why `./fc.sh scale 55` is refused and
why `SIM_MAX_VEHICLES=60` cannot lift the cap. See the "50-vehicle cap" section
of [`db/README.md`](../README.md) for why that refusal is worth having.

---

## `004_retention_rollup_state_and_roles.sql` — making it survivable

The largest migration, and the one that turns a demonstration into something
that can run for more than a few days. Reviewed as cluster CL-4 of
[`review/findings.md`](../../review/README.md).

### Compression and retention

```sql
ALTER TABLE readings SET (...segment by vehicle_id, metric...);
SELECT add_compression_policy('readings', INTERVAL '24 hours');
SELECT add_retention_policy('readings',   INTERVAL '7 days');
```

Raw readings are compressed after a day and dropped after a week. This is the
arithmetic that matters: 50 cars × 10 metrics × 1 Hz is about 43 million rows
and 3–4 GB per day, against a 20 GiB storage claim.

### Continuous aggregates

| View | Bucket | Retained for |
|---|---|---|
| `readings_1m` | 1 minute | 90 days |
| `readings_1h` | 1 hour | 365 days |

These are pre-computed rollups refreshed on a policy. Dashboards and the read
API query them instead of the raw hypertable, which is both much faster and the
reason raw data can be dropped after a week without losing history.

### `rollup_state`

A per-vehicle **watermark** recording how far the SQL rollups have progressed.
Without it, the trip derivation would either re-scan the whole table on every
pass or scan a fixed window and silently miss anything older. The watermark only
ever moves forward, and is stored per vehicle so that one stalled car cannot
hold back the rest.

### The four login roles

So that no service connects as the table owner. See the roles table in
[`db/README.md`](../README.md) for the full grant list and for why `grafana_ro`
holds the broad `pg_read_all_data` rather than a narrow grant.

This migration also calls `ALTER DEFAULT PRIVILEGES`, so that a table added by
some future migration is usable by the writer without a follow-up grant. A
table-level `GRANT` applies only to tables that already exist — the omission
would surface months later as a permission error on new functionality.

### What this migration deliberately does *not* do

Finding A-103 is **not** addressed here. Its preferred fix escalates an open
warning in place, inside the processor's alert statement, rather than adding
`severity` to the `alerts_one_open` index. The index is left unchanged on
purpose: "one open alert per vehicle and kind" is the invariant the escalation
depends on.

---

## Querying the schema by hand

```bash
./fc.sh psql                                   # interactive shell
./fc.sh psql -c "SELECT count(*) FROM readings;"

# What policies are actually installed?
./fc.sh psql -c "SELECT * FROM timescaledb_information.jobs;"

# Which chunks are compressed?
./fc.sh psql -c "SELECT * FROM timescaledb_information.chunks WHERE hypertable_name='readings' LIMIT 5;"

# Open alerts
./fc.sh psql -c "SELECT vehicle_id, kind, severity, detail FROM alerts WHERE closed_at IS NULL;"
```

---

## Adding a migration

1. Number it next: `005_<short_description>.sql`.
2. Open with a header comment stating **why** it exists, what failure it
   prevents, and which findings or plan sections it closes. These comments are
   written for AI agents — be dense and technical, not gentle.
3. Prefer idempotent forms (`IF NOT EXISTS`, `if_not_exists => TRUE`,
   `ON CONFLICT DO NOTHING`).
4. If you add a table, confirm the roles can use it. `ALTER DEFAULT PRIVILEGES`
   from 004 should cover it; verify rather than assume.
5. **Never edit an applied migration.** The bookkeeping table records filenames,
   so an edit is simply never re-applied.
6. Update this README with the new file.
7. Verify both directions:
   ```bash
   ./fc.sh nuke && ./fc.sh up    # applies from scratch
   ./fc.sh up                    # proves it is skipped the second time
   ```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Your edit to an existing migration does nothing | Already recorded as applied | Write a new migration, or `./fc.sh nuke` |
| `foreign key violation` on a reading insert | A vehicle row does not exist — usually a fleet scaled past 50 | Stay at or below 50, or seed more vehicles |
| `relation "readings" does not exist` | The migration has not run yet | Retried by the consumer by design; check the migrate logs |
| Two open alerts for the same condition | `alerts_one_open` was altered | Restore the index; escalate in place instead |
| Duplicate reading rows | `readings_pk` is missing | Restore it; it is what makes retries safe |
| A dashboard breaks after a grant change | Continuous aggregates have internal hypertables a narrow grant misses | This is why `grafana_ro` holds `pg_read_all_data` |
| Disk filling despite migration 004 | A policy failed to register | `SELECT * FROM timescaledb_information.jobs;` and check for failures |

---

## Related reading

- [`db/README.md`](../README.md) — how migrations are applied
- [`services/stream-processor/README.md`](../../services/stream-processor/README.md) — the only writer, and the SQL rollups
- [`services/fleet-api/README.md`](../../services/fleet-api/README.md) — the only reader, and where scope is enforced
- [`deploy/grafana/README.md`](../../deploy/grafana/README.md) — what the dashboards query
