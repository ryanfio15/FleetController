# Wave 1 commit plan — one finding per commit

Built from the five fixer reports' hunk-to-finding maps. **Nothing is committed until its reviewer
has returned APPROVE.** Order is chosen so that each commit leaves the suite green and so that
coupled edits land adjacent to each other.

Baseline to protect at every step: Phase 0's **62 passed**, both overlays rendering (48/47), Envoy
config validating. Current tree: **386 passed, 5 skipped, 0 failed**, diff byte-identical with and
without `--ignore-cr-at-eol` across all files.

## Commit message convention

```
<FINDING-ID>: <what changed, imperative>

<why it mattered — one or two sentences from the finding>
<what verifies it — the test or command>

Reviewed-by: <reviewer> (round N)
Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
```

## Group 1 — shared model and contract (F1 / A1)

| # | Finding | Files | Notes |
|---|---|---|---|
| 1 | **A-004** | `models.py` (`TS_MAX_AGE`/`TS_MAX_SKEW`, `_bounded`), `test_models.py` | land first: the other model findings sit beside it |
| 2 | **A-001** | `models.py` `BATCH_ID_PATTERN`, `main.py` `_stream_config` header flags, `test_models.py`, `test_ingest_contract.py` | **carries all of `_stream_config()`** incl. A-006's `discard=NEW` and the `deny_purge` one-way-door comment — unsplittable, note it in the message |
| 3 | **A-002** | `models.py` `VEHICLE_ID_PATTERN` (tightened, `.` dropped), tests | **narrows an accepted contract** — flag in the message |
| 4 | **A-014** | `models.py` `MAX_DTCS_PER_BATCH`, tests | narrows the accepted batch |

## Group 2 — ingest boundary (F1 / A1)

| # | Finding | Files | Notes |
|---|---|---|---|
| 5 | **A-008** | `main.py` background connect, `_drop_connection`, `_maintain_jetstream`, `lifespan`, `readyz`, `settings.py`; `test_ingest_contract.py` | **must precede A-006** per the finding; public readiness-semantics change |
| 6 | **A-006** | `main.py` gauges/histogram/`_refresh_stream_gauges`; `test_ingest_contract.py` | `discard=NEW` itself already landed in commit 2 — say so |
| 7 | **A-101 (ingest half)** | `main.py` `_dlq_stream_config`/`_declare`, `settings.py` | F2's finding, F1's file — commit **with or adjacent to** F2's A-101 |
| 8 | **A-003** | `main.py` size block, `settings.py`, `ingest-api/Dockerfile` CMD, `envoy.yaml` timeouts + Buffer; `test_ingest_contract.py`, `test_envoy_config.py` | Dockerfile also holds F4's A-319 hunk — **two findings, one file** |
| 9 | **A-011** | `envoy.yaml` `max_request_headers_kb`, `per_connection_buffer_limit_bytes`, `max_active_downstream_connections: 64`; `test_envoy_config.py` | `local_ratelimit` deliberately **not** implemented → §6 |
| 10 | **B-110** | `envoy.yaml` `circuit_breakers` (24/24/32); `test_envoy_config.py` | **B2's finding.** Test asserts against A-011's cap, so 9 and 10 are coupled by assertion |
| 11 | **A-012** | `envoy.yaml` listener + HCM `access_log`, `main.py` 202 line, `fc_common/logging.py`, `Dockerfile`; `test_logging.py`, `test_ingest_contract.py` | uvicorn half **withdrawn**; `logging.py` is shared — A1 to confirm no fleet-api regression |
| 12 | **A-013** | (none of its own — closed by A-012's `verified` field) | commit only if A1 rules it closed; otherwise record in §5 |

## Group 3 — processor, SQL, migration 004 (F2 / A2)

| # | Finding | Files | Notes |
|---|---|---|---|
| 13 | **A-102** | `rollup.py` `pg_try_advisory_xact_lock` | one line, independent |
| 14 | **A-101** | `main.py` SQLSTATE classification, `PoisonBatch`, `_to_dlq`, `_reject`, consume loop; `settings.py`; `test_processor_ack.py` | **CRITICAL.** Deviation from the prescribed fix, **approved as better** — record that |
| 15 | **A-112** | `main.py` `_extend_ack_deadlines`, `executemany`, `_dedupe_alerts` | taken because `max_deliver` 1000 moved its bound 5 → 1000 |
| 16 | **A-103** | `main.py` `OPEN_ALERT` guarded `DO UPDATE` + `RETURNING`, counter | alert-semantics change, user-approved |
| 17 | **A-107** | `rollup.py` `CLOSE_STALE` battery branch | |
| 18 | **A-109** | `rollup.py` `WEAK_CHARGING` lateral + `RPM_MATCH_TOLERANCE`, `CLOSE_STALE` | **severity raised by A2 mid-pass.** Resting-voltage rule NOT done — A2 to rule |
| 19 | **A-110 (partial)** | `rollup.py` `run_once`/`_run_statement` one-txn-per-statement + `ExceptionGroup` | the half CR-4 required; **histogram still open** |
| 20 | **A-104 + A-105** | `rollup.py` `lagged`/`gaps AS MATERIALIZED`, `LEFT JOIN rollup_state`, `ADVANCE_TRIPS_WATERMARK`, `MAX_SCAN_HOURS 3`, `WATERMARK_AGE` | **4,587 → 782 ms, byte-identical output.** Two findings, one statement — unsplittable |
| 21 | **A-108** | `main.py` `UPSERT_DTC` episode conflict + `CLEAR_STALE_DTC` | |
| 22 | **004 migration** | `db/migrations/004_…sql` + `001_init.sql` comment | **one commit, many findings** — A-106, A-111, A-108 indexes, A-104/A-105 `rollup_state`, A-127 + `grafana_ro`/`fleet_exporter`. Triage says "one migration, one review"; enumerate the closed IDs in the message |
| 23 | **B-005** | `stream-processor/app/settings.py` `db_pool_max 4 → 2` | **B1's finding**, pulled into Wave 1 by B2's analysis |
| 24 | **A-127** | (covered by 22's role DDL) | roles **created but unused** — do not record as closed |

## Group 4 — fleet-api and web-ui (F3 / A3)

| # | Finding | Files | Notes |
|---|---|---|---|
| 25 | **A-210** | `fleet-api/app/settings.py` `db_dsn` required | independent |
| 26 | **A-206** | `main.py` `open(wait=False)` | independent |
| 27 | **A-204** | `settings.py` pool/acquire/stmt timeout + `max_window_hours`, `main.py` `_Unavailable` + 503 + `Retry-After` | |
| 28 | **A-208** | `queries.py` `make_interval` ×3 incl. `_stale` and `SUMMARY`, `series_window`, `main.py` | premise **proved** in a container by both F3 and A3 |
| 29 | **A-205** | `queries.py` `LEFT JOIN LATERAL` + conventions, `test_fleet_scope.py` tripwire reshape | the round-1 narrowing was a **live regression**; residual gauge behaviour declared |
| 30 | **A-207** | `main.py` metrics/middleware/`_route_label`, `fleet-api/Dockerfile` | `QUERY_SECONDS` label renamed `route` → `statement` |
| 31 | **A-202** | `settings.py` `allow_dev_identity=False` | |
| 32 | **A-203** | `settings.py` `allow_dev_writes=False`, `identity.py` `Caller.may_write`, `main.py` gate, `docker-compose.yml` one env line | **user-chosen opt-in flag.** Compose file also holds F4's hunks |
| 33 | **A-201** | `app.js` `grafanaSection`/`syncGrafanaNav`, `index.html`, tests | **CRITICAL — stays OPEN.** Browser half only; Grafana/manifest half is Wave 2 |
| 34 | **A-209** | `web-ui/nginx.conf`, `deploy/compose/web-ui-gateway.conf` scoped `/grafana/` block | cluster-side `frame-ancestors` gap → Wave 2 |

## Group 5 — sim, shell, build, CI (F4 / A4 — **fully approved**)

| # | Finding | Notes |
|---|---|---|
| 35 | **A-005** | `batch_id` stability across retries |
| 36 | **A-303** | lease + pid-based theft detection + `LeaseLost`. Inherited version **failed the finding's own Verify** |
| 37 | **A-304** | exhaustion message naming the migration and the FK |
| 38 | **A-305** | split sample/forward loops |
| 39 | **A-327** | `refresh_claim()` hoisted |
| 40 | **A-310** | HTTP-date `Retry-After` |
| 41 | **A-311** | drain paced by `batch_seconds` — 1,000 readings/s/sim. **B2 still owes the derivation of `4`** |
| 42 | **A-307** | Compose `SIM_BATCH_SECONDS` fallback |
| 43 | **A-313** + **A-314** | `fault` arm — **one arm, two findings, not splittable** |
| 44 | **A-301** + **A-336** | Compose loopback binding — **same edit**, A-336 adds the rationale |
| 45 | **A-308** | `restart: unless-stopped` ×8 |
| 46 | **A-309** | `nuke` confirmation + `Makefile` `YES` |
| 47 | **A-302** | `verify` can fail + `running_sim_count()`. **Open sub-item: `dc ps -q` counts running only** |
| 48 | **A-312** + **A-316** | `make-ca.sh` guard + `umask`/`chmod 755` — adjacent, separable |
| 49 | **A-321** | `psql` TTY + argv |
| 50 | **A-322** | unknown subcommand exits non-zero |
| 51 | **A-323** | `k8s-deps` re-runnable; metrics-server ordering |
| 52 | **A-315** | `.dockerignore` `**/` prefixes |
| 53 | **A-319** | Dockerfile layer order ×4 |
| 54 | **A-317** | web-ui `USER 101` + `/run`. **The build proved the round-1 image would not start** |
| 55 | **A-324** + **A-320a** | `requirements-dev.txt` + CI install. **A-324 not closed until the README line lands** |
| 56 | **A-325 (comment half)** | relabelled; finding **stays open** |

## Group 6 — FABRIC (F7 / C — **fully approved**)

| # | Finding | Notes |
|---|---|---|
| 57 | **C-032** | dead `node_tiers` + its only caller |
| 58 | **C-018** | timeouts everywhere + 15-min monotonic deadlines + AST guard |
| 59 | **C-015** | `write_private_file`/`restrict_to_current_user`, kubeconfig perms, narrowed `fdopen` guard |
| 60 | **C-014** | join token redaction, wired at both call sites |
| 61 | **C-004** | `remote()` check + installer no longer a pipeline |
| 62 | **C-006** | name-keyed node lookup (incl. inherited `slice_nodes_by_name`) |
| 63 | **C-017** | `render_overlay` placeholder validation |
| 64 | **C-003** | `lease_days` honoured + `--lease-days` |
| 65 | **C-005** | agent registration + tier-label assertions |
| 66 | **C-002** + **C-021** | rollout verification + IngressClass wait + terminal-state fast fail + drift test. **Two findings, one call site** |
| 67 | **C-007** | `cmd_reset` PGDATA + conditional summary |
| 68 | **C-031** | `cmd_destroy` guard + kubeconfig unlink scoping |
| 69 | **C-008** | cleanup on failure, `on_create` before `submit()`, `slice_was_submitted`, honest delete reporting |
| 70 | **C-010** | `renew(days=)` + shorten guard + `--force` |
| 71 | **C-028 (PARTIAL)** | `register_secret(password)` only — **argv exposure still open** |
| 72 | **C-009 (PARTIAL)** | duplicate-create quota leak closed — `find_slices_any_state`, `check_no_teardown_in_progress`, `warn_on_duplicate_slices`. **Adopt-any-state half still open**, see below |
| 73 | **C-001** | `:dev` tag resolution, `fc.sh k8s-push`, READMEs, overlay | 

## Deliberately not committed

- **A-011's `local_ratelimit`** — arithmetic in §6. The finding's 2 req/s is 6× *below* the demo load.
- **A-211** (pagination), **A-217** (`/trips` → `200 []`) — API-contract changes, §6.
- **A-318** (digest-pinned base images) — cannot verify a digest resolves without a build.
- **A-320b/c/d** (ruff, gitleaks, integration job), **A-306**, **A-326**, **A-328**, **A-325 proper**.
- **C-016, C-022, C-023, C-024, C-026**, `destroy --yes` for a named foreign slice — §6, per C's ruling
  that explicit intent is a different class from implicit harm.

## Still OPEN after Wave 1 — must not read as closed

1. **A-201 (CRITICAL)** — browser half only. Grafana anonymous Admin and 8 unscoped rawSql panels
   remain in both environments.
2. **A-127 / B-201 / B-211 roles** — created, verified, unused. Wave 2 repoints the DSNs; A2's
   six-step checklist in `review-A2.md` §A-127 is the authority, including the
   `ALTER DEFAULT PRIVILEGES` trap.
3. **A-128** (new) — processor's unguarded `pool.open(wait=True, timeout=60)` crash-loops on every
   healthy FABRIC first boot.
4. **A-302's `dc ps -q`** hole, **A-324's** README line, **A-320's** remaining parts,
   **A-110's** histogram, **A-109's** resting-voltage rule, **C-028's** argv.
