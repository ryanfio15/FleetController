# `services/stream-processor/app/` — source modules

Four modules: the consumer loop, the single-sample alert rules, the SQL rollups,
and configuration.

Parent: [`services/stream-processor/README.md`](../README.md)

| File | Lines | Responsibility |
|---|---|---|
| `main.py` | 511 | The consumer loop, the write transaction, and the acknowledgement/retry/dead-letter decision |
| `rollup.py` | 467 | The timed SQL pass: trips, sustained-condition alerts, and the watermark |
| `alerts.py` | 38 | Alert rules that can be decided from one sample |
| `settings.py` | 84 | Configuration, read from `PROCESSOR_`-prefixed environment variables |

---

## `main.py` — the consumer

### The loop

1. Pull up to `fetch_batch` (100) messages, waiting at most
   `fetch_timeout_seconds` (1 s).
2. Parse each against `fc_common.TelemetryBatch`. A malformed payload is
   condemned straight away — the contract is checked here, so a message that
   cannot be parsed is poison by definition and never reaches the database.
3. Open a transaction: insert readings, upsert trouble-code episodes, open
   single-sample alerts.
4. Commit.
5. **Then** acknowledge.

Step 5 after step 4 is the whole correctness argument. A crash between them
causes redelivery, and the unique index on `readings` turns the duplicate into a
no-op.

### The retry decision

Implemented as a classification of the PostgreSQL error code. The three outcomes
are NAK-with-backoff, dead-letter-then-terminate, and — for anything
unrecognised — NAK, because failing safe means keeping the data. The full table
of codes is in the [service README](../README.md#retry-versus-discard--the-most-important-logic-in-the-service).

Two orderings matter and both are tested:

- **Dead-letter publish happens before termination.** If the publish fails, the
  message stays on the stream rather than disappearing.
- **`undefined_table` is infrastructure, not poison.** It means the migration
  has not finished; treating it as poison would dead-letter a cold start.

### Startup

The database is **waited for, not required**. A database that is not ready yet
is a retry, not a fatal error — but the wait still honours a shutdown signal, so
a pod being drained during a database outage terminates promptly instead of
hanging until it is killed.

### The trouble-code upsert

Keyed on the **open episode**, not on the code alone. That is what makes a code
reported every second for ten minutes one episode with a duration rather than
600 rows.

---

## `rollup.py` — the SQL pass

Runs every `INTERVAL_SECONDS` (60). Takes a PostgreSQL **advisory lock**
(`LOCK_KEY = 0x11E7C0`, arbitrary but stable across replicas) so exactly one
replica performs the pass. The lock is transaction-scoped, so a crash releases
it without a cleanup path.

### The statements

| Name | Derives |
|---|---|
| `SUSTAINED_OVERHEAT` | Coolant above the warning threshold for long enough to be real rather than a spike |
| `WEAK_CHARGING` | Charging voltage staying low while the engine runs |
| `CLOSE_STALE` | Closes alerts whose condition no longer holds. Mirrors the condition that opens the weak-battery alert — a test asserts the two agree. |
| `CLEAR_STALE_DTC` | Closes trouble-code episodes no longer being reported |
| `TRIPS` | Gap-and-island detection; a `TRIP_GAP` of 180 seconds ends a trip |
| `ADVANCE_TRIPS_WATERMARK` | Moves the per-vehicle watermark forward |
| `WATERMARK_AGE_QUERY` | Feeds the watermark-age metric |

### The bounds, and why each exists

| Constant | Value | Purpose |
|---|---|---|
| `STATEMENT_TIMEOUT` | `30s` | Server-side cap, so a pathological plan cannot run forever |
| `MAX_SCAN_HOURS` | 3 | Ceiling on how far back any statement scans. Without it, a rollup would get slower every day until it exceeded its own timeout. |
| `MAX_FIXED_SCAN_MINUTES` | 5 | Tighter bound for the fixed-window statements |
| `WATERMARK_SLACK` | `10 minutes` | Overlap so a reading arriving slightly late is not skipped |
| `TRIP_GAP` | `180 seconds` | What separates two journeys |
| `RPM_MATCH_TOLERANCE` | `2 seconds` | Tolerance when joining engine speed to another metric's timestamp |

Properties the tests hold in place:

- Every statement reading the hypertable is **time-bounded**.
- No statement scans wider than its configured horizon.
- The scan horizon leaves room inside the statement timeout — the bound is
  useless if the query it permits cannot finish.
- The watermark **only ever moves forward**, is never dragged forward to the
  horizon (which would skip unprocessed data), and is stored **per vehicle**.
- Trips are **watermark-driven**, not fixed-window.
- The trip measurement join does not pull every metric — only what it needs.
- A failing statement does not roll back the ones before it.

### Metrics

| Metric | What it shows |
|---|---|
| `processor_rollup_passes_total{outcome}` | Passes, labelled by outcome |
| Watermark age gauge | How far behind the rollup is — the signal that the pass is wedged |

The watermark-age gauge is the one to alert on. A rollup that stops produces no
errors; it simply stops deriving trips and alerts, which looks like a quiet
fleet.

---

## `alerts.py` — single-sample rules

Thirty-eight lines. Only rules that need **one sample** live here: a coolant
reading already past the critical threshold, for example, needs no history.

Anything needing history is in `rollup.py` instead. This split is the practical
form of the statelessness rule — see
[the service README](../README.md#why-stateless-matters-so-much).

The thresholds themselves come from `fc_common.obd`, so "too hot" has one
definition shared with the simulator.

### Escalation

When a warning becomes critical, the open alert row is **updated in place**
rather than a second row inserted. This relies on the `alerts_one_open` unique
partial index, which permits one open alert per `(vehicle_id, kind)`. Severity
is deliberately not part of that index — including it would allow an open
warning and an open critical for the same condition at once, which is exactly
the duplicate the index prevents. This is finding A-103, fixed here rather than
in the schema.

---

## `settings.py` — configuration

`pydantic-settings` with `env_prefix="PROCESSOR_"` and `extra="ignore"`.

`db_dsn` has **no default** and is required. A default would be a connection
string pointing somewhere, and "somewhere" is the wrong answer for a credential.

The full table is in the [service README](../README.md#configuration). The two
settings most likely to cause confusion:

- **`fetch_timeout_seconds`** is a latency floor that reports no error when
  exceeded.
- **`db_pool_max` is only 2.** Six replicas with a large pool would exhaust the
  database's connection limit. Raising it is not a free performance win.

---

## Changing this service

1. Read the inline comments — the retry classification and the rollup bounds
   each record the failure they prevent.
2. Run the tests:
   ```bash
   python -m pytest tests/unit/test_processor_ack.py \
                    tests/unit/test_rollup_statements.py -v
   ```
   `tests/unit/test_rollup_sql.py` additionally exercises the SQL against a real
   database and is skipped unless `FC_TEST_DSN` points at a throwaway instance.
3. **Never add in-memory per-vehicle state.** It will pass every test you write
   and be wrong in production. Put it in SQL.
4. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1.

---

## Related reading

- [`services/stream-processor/README.md`](../README.md) — configuration, gotchas, the scaling argument
- [`db/migrations/README.md`](../../../db/migrations/README.md) — the tables, indexes and `rollup_state`
- [`libs/fc_common/fc_common/README.md`](../../../libs/fc_common/fc_common/README.md) — the model and the thresholds
