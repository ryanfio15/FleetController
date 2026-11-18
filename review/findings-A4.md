# findings-A4 — vehicle-sim, shell, build, CI, test coverage

Reviewer A4. Slice: `services/vehicle-sim/**`, `tests/unit/**`, `fc.sh`, `Makefile`,
`tools/certs/make-ca.sh`, `deploy/compose/docker-compose.yml`, `.github/workflows/ci.yml`,
`.dockerignore`, `.env.example`, `.gitignore`, `.gitattributes`, `README.md`, plus a cross-cutting
pass over all five Dockerfiles. Baseline reproduced: 62 passed. `make-ca.sh` reviewed but
deliberately **not run**. `tools/certs/out/` never read.

## HIGH

### A-301 — Compose publishes NATS (unauthenticated) and Postgres on all host interfaces
`deploy/compose/docker-compose.yml:50` (also `:22`, `:75`, `:189`)

`ports: ["4222:4222", "8222:8222"]` on a NATS running with no authentication, and `5432:5432` on
TimescaleDB with the example password `fc.sh:74-77` auto-copies into `.env` on first run. Anyone
on the same L2 (campus wifi, hotel, café) can publish directly to `TELEMETRY.*` and insert
fabricated readings for any `vehicle_id`, bypassing ingest's validation and the cert-CN identity
model that is this project's headline security property — and can read/write the whole database.
`README.md:173-176` documents the *in-Docker-network* XFCC forgery risk but says nothing about
these four ports being LAN-exposed, so this is an undocumented gap, not an accepted one. Every
host-port use case in the repo is localhost-only.

**Fix:** prefix all four with the loopback address — `"127.0.0.1:5432:5432"`,
`"127.0.0.1:4222:4222"`, `"127.0.0.1:8222:8222"`, `"127.0.0.1:8080:8080"`, and the
`${GRAFANA_PORT}`/`${WEB_UI_PORT}`/`${FLEET_API_PORT}` mappings likewise.

**Verify:** `docker compose config | grep published` shows no `0.0.0.0`; from a second machine on
the subnet `nc -z <laptop-ip> 4222` and `psql -h <laptop-ip>` both fail, while `./fc.sh verify` and
`http://localhost:8088/` still pass.

### A-302 — `verify` never compares anything and always exits 0
`fc.sh:130-151` (and `k8s-verify`, `:302-325`, identical)

Prints a result table then the *string* `"PASS if readings_last_minute > 0 and seconds_behind < 5."`
It never compares and always exits 0 (`psql` only trips `set -e` if the SQL itself errors).

**Why it matters:** the Stage 0 and Stage 2 exit criteria — the most important gate in plan §3 —
are enforced by a human squinting at a table. A stalled pipeline, one 400 s behind, and zero rows
all exit 0, so `verify` cannot be used in CI, in `k8s-up`, or by `fleetctl.py`, and it silently
blesses the two latency-floor regressions plan §14 calls "the most transferable lesson of Stage 0".
It also never checks `vehicles` against the configured fleet size, so a silently shrunken fleet
(A-303, A-308) passes.

**Fix:** read the three numbers with `psql -tAq -c` into shell vars and assert:
`[[ $readings -gt 0 ]]`, `awk 'BEGIN{exit !('"$behind"' < 5)}'`,
`[[ $vehicles -eq ${SIM_COUNT:-3} ]]`; print `PASS`/`FAIL: <which check>` and `exit 1` on failure.
Keep the table as extra output.

**Verify:** `./fc.sh verify; echo $?` → 0 on a healthy stack; delete the last minute of readings and
re-run → non-zero naming `readings_last_minute`.

### A-303 — the ordinal claim is a tombstone, not a lease; a killed sim leaks its identity forever
`services/vehicle-sim/app/identity.py:48-62`

The `O_EXCL` claim **is** genuinely atomic (local overlay2/ext4 on the `sim-identity` named
volume — the race question is answered; two sims cannot both win an ordinal). The defect is that
release happens only via `atexit` (:56), the hostname written at :55 is never read back, and there
is **no reaper anywhere in the repo** (`grep` for `.claim` finds only these two lines).

**Why it matters:** a SIGKILL, OOM-kill, `docker kill` or host crash leaks an ordinal permanently.
After *k* leaks, `./fc.sh scale 50` can only place 50−*k* cars: the last sims take ordinals the
operator did not intend or hit the `RuntimeError` at :59 and exit — and with no restart policy
(A-308) the fleet silently runs short, which `verify` does not notice (A-302). A restarted sim also
never reclaims its *own* ordinal, so identity is not stable across restarts; the day plan §16 step
4 mounts per-vehicle certs under Compose, that becomes a CN/ID mismatch and a 403 storm. The only
cleanup today is `./fc.sh nuke`, which also destroys the database.

**Fix:** make it a lease. Write `f"{socket.gethostname()}\n{time.time()}"`; on startup *first* scan
for a `.claim` whose recorded hostname equals `socket.gethostname()` and reuse that ordinal
(covers container restart); then treat any claim whose `mtime` is older than `3 × lease_seconds` as
stale — `os.unlink` and re-attempt the `O_EXCL` create, falling through to the next ordinal on
`FileExistsError` so two racing reapers cannot both win. Refresh `os.utime(path)` once per batch
from the `main.py:163` batch boundary.

**Verify:** start 3 sims, `docker kill` one, confirm its `.claim` persists; after
`lease_seconds × 3`, start a replacement and confirm it takes the *dead* ordinal, not `sim-car-3`.

### A-304 — the exhaustion error advises raising a cap that the DB seed does not support
`services/vehicle-sim/app/identity.py:59-62` + `fc.sh:327-338`

The error tells the operator to *"raise SIM_MAX_VEHICLES"*, and `k8s-scale N` has no upper bound at
all. `db/migrations/003_vehicle_ids_ordinal.sql:29` seeds exactly `generate_series(0, 49)`, and
`readings.vehicle_id REFERENCES vehicles`.

**Why it matters:** following the sim's own advice (or `./fc.sh k8s-scale 60`) produces
`sim-car-50`+, which ingest accepts with **202** (it checks CN/body equality, not existence), then
the processor's insert raises a FK violation → `nak(delay=5)` → 5 deliveries → gone, every 2
seconds, forever. Silent total data loss for those vehicles, with a 202 telling the device
everything is fine. The three numbers (`SIM_MAX_VEHICLES=50`, the 50-row seed, the overlay
`replicas`) are coupled and the coupling is written down nowhere.

**Fix:** (a) change the error text to point at the seed migration, not the env var; (b) guard
`scale`/`k8s-scale` with `[[ "$n" -le ${SIM_MAX_VEHICLES:-50} ]] || die`; (c) have the processor
distinguish `psycopg.errors.ForeignKeyViolation` and `msg.term()` with a counter rather than
nak-looping — a batch for a nonexistent vehicle will never become valid (this is A2's A-113).

**Verify:** `SIM_MAX_VEHICLES=60 ./fc.sh scale 55` must refuse; with the guard removed, curl a batch
for `sim-car-99` and watch the DLQ grow while ingest returns 202.

### A-305 — sampling and forwarding share one coroutine, so ~80% of an outage window is never generated
`services/vehicle-sim/app/main.py:163-182`

`await forwarder.flush(...)` (:177) blocks the sample loop for the full POST timeout plus the
backoff: `_back_off` sleeps up to `30 × 1.2 = 36 s` (:113) and `flush` drains the entire buffer
before returning.

**Why it matters:** during an outage the sim does not buffer a continuous timeline — it *stops
generating one*. Walking the backoff ladder (1,2,4,8,16,30) against a 60 s NATS outage yields ~61 s
of sleeping against ~12 s of sampling, so roughly 80% of the readings in the "gap" are never
created. Plan §6.5's demo claim ("kill NATS for two minutes, watch the gap fill in") and
`README.md:87`'s "2,701 readings backfill" both describe a partial backfill over a permanently
sparse window. Compounding: `car.step(period)` advances model time by one `period` per *iteration*
regardless of wall clock, so after a stall the drive-cycle state desynchronises from the
`datetime.now()` timestamps — the car teleports.

**Fix:** split them. An `asyncio.Queue` (or the existing deque) between a `sample_loop()` task that
only ever sleeps `period` and a `forward_loop()` task that owns the POST and the backoff;
`asyncio.gather` both under the shutdown event. Also drive `car.step()` from measured wall-clock
delta rather than the nominal `period`.

**Verify:** `docker compose pause nats`; after 90 s unpause, then
`SELECT count(*) FROM readings WHERE ts BETWEEN <pause> AND <unpause>` should be ≈
`90 × 10 × n_sims`, not ≈20% of it.

## MEDIUM

### A-306 — the store-and-forward buffer is in memory, not the on-disk ring §6.5 specifies
`services/vehicle-sim/app/main.py:44` / `settings.py:40`

`collections.deque`. The drop end is correct (`extend` evicts from the left = oldest, overflow
counted at :52) and `extendleft(reversed(chunk))` at :75/:89 preserves order correctly on re-queue
— both checked and right. But a pod restart, an OOM-kill at the 128Mi limit, or any unhandled
exception (A-310) discards up to 30 minutes of readings — precisely the data the feature exists to
protect — and the sim never regenerates history.
**Fix:** implement the documented on-disk ring (append JSONL to `{identity_dir}/{vehicle_id}.buf`,
truncate-and-rewrite on drain, cap by line count, ~30 lines) **or** amend plan §6.5 to say
in-memory and state the restart-loss window in README's known limitations. The former makes the
§6.5 claim true; the latter is honest but gives up the feature.
**Verify:** fill the buffer by pausing ingest, `docker compose restart vehicle-sim`, unpause, and
confirm the pre-restart readings arrive.

### A-307 — `SIM_BATCH_SECONDS` fallback is 10, the exact pre-§14 value that blew the 5 s SLO
`deploy/compose/docker-compose.yml:114`

`settings.py:32` defaults to `2.0` and `deploy/k8s/base/vehicle-sim.yaml:95` hardcodes `"2"`; this
is the only place in the repo where the regressed value survives. `.env.example:16` sets 2, so the
happy path is fine — but anyone running `docker compose -f …` directly, or whose `.env` predates
that line, silently gets an 11 s worst-case end-to-end latency, and `verify` will not flag it
(A-302). **Fix:** change the fallback to `:-2`. **Verify:** `rm .env && docker compose config |
grep SIM_BATCH_SECONDS` shows 2.

### A-308 — no `restart:` policy on any Compose service
`deploy/compose/docker-compose.yml:14-192` (only `migrate: restart: "no"` at :43)

Any crash is permanent until a manual `./fc.sh up`: one sim dying shrinks the fleet silently, one
processor dying stops all writes while ingest keeps returning 202 and JetStream keeps accepting.
This is the multiplier on A-303, A-304, A-310 and A-327, and it makes the 30-minute 50-sim Stage 1
load run unattended-hostile. **Fix:** `restart: unless-stopped` on timescaledb, nats, ingest,
processor, vehicle-sim, fleet-api, web-ui, grafana. **Interacts with A-303 — fix the lease first**,
or auto-restart burns through ordinals faster. **Verify:** `docker compose kill -s KILL <a sim>`;
within seconds it is running again and `verify` still reports `vehicles = SIM_COUNT`.

### A-309 — `fc.sh nuke` destroys all volumes with no confirmation
`fc.sh:100`

`nuke) dc down -v ;;` — no confirm, no dry run, no `--yes`. Also exposed as `make nuke` and listed
in `README.md:57` one slash away from `down`. A single mistyped word erases the database, the
durable JetStream buffer and all demo evidence. **Fix:** require an interactive confirm with a
`--yes` bypass. **Verify:** `./fc.sh nuke` prompts and aborts on Enter; `--yes` proceeds;
`echo n | ./fc.sh nuke` exits non-zero with volumes intact.

### A-310 — an HTTP-date `Retry-After` kills the process
`services/vehicle-sim/app/main.py:90-91`

`wait = float(retry_after) if retry_after else None`. RFC 7231 allows HTTP-date form;
`float()` raises `ValueError`, which nothing catches — the `try` at :70 wraps only the POST and
`run()`'s `try/finally` (:148-184) has no `except`. The exception propagates out of `run()` and
terminates the process; with no restart policy (A-308) that car is gone for the rest of the run,
silently. ingest sends an int, but Envoy, ingress-nginx or any future intermediary need not. Same
class at :71: `httpx.InvalidURL` from a bad `SIM_INGEST_URL` is not an `httpx.HTTPError` and is
also fatal. **Fix:** `try: wait = float(retry_after) except (TypeError, ValueError): wait = None`,
plus a broad `except Exception: log.exception(...); await self._back_off()` around the `while` body.
**Verify:** unit-test `flush` against a stub returning 503 with
`Retry-After: Wed, 21 Oct 2026 07:28:00 GMT`; the chunk must re-queue and the loop survive.

### A-311 — the recovery drain is unthrottled; jitter is present but irrelevant to the real herd
`services/vehicle-sim/app/main.py:58-62, 109-119`

Jitter *is* there (:113, `uniform(0.8, 1.2)`, drawn from the module-global `random` so sims are
independently seeded — the per-vehicle `random.Random(vehicle_id)` at :126 correctly does **not**
feed it). But ±20% means 50 sims pinned at the 30 s ceiling re-converge into a 12-second window —
and more importantly, the instant one 202 arrives `self.backoff` resets to 1.0 (:83) and the
`while self.buffer` loop fires up to 40 back-to-back 500-reading POSTs with no pacing, no
concurrency cap and no re-check of load. 50 sims × 20,000 buffered readings = 1,000,000 readings
hurled at a just-recovered ingest in seconds — the most likely way to drive it straight back into
503 (JetStream limits), i.e. a self-sustaining oscillation. It is also exactly when the lag spike
is supposed to demonstrate KEDA (§15 notes steady-state lag is only ~40, so *this* burst is the
demo). **Fix:** decorrelated/full jitter —
`wait = random.uniform(settings.retry_base_seconds, min(self.backoff, settings.retry_max_seconds))`
— and cap the drain: break out of `flush` after `settings.max_batches_per_flush` (e.g. 4) chunks per
call, returning to the sample loop between. Once A-305 splits the tasks this gives a steady
rate-limited backfill. **Verify:** 50 sims, pause ingest 5 min, unpause, graph
`ingest_requests_total{status="503"}` — flat on recovery after the fix; spikes today.

### A-312 — no numeric validation on `make-ca.sh` or `fc.sh scale`
`tools/certs/make-ca.sh:25,75,95` and `fc.sh:105,328`

`make-ca.sh abc` evaluates `$((COUNT - 1))` with `COUNT=abc` → bash treats the unset name as 0 →
`seq 0 -1` emits nothing → **zero client certs are issued**, the script exits 0, and :95 prints
`"Wrote 1 leaf certs"`. `make-ca.sh 0` does the same. (Bash arithmetic also evaluates array
subscripts, so a crafted `COUNT` is an injection vector — low risk from a local CLI arg, same
one-line fix.) `fc.sh scale`/`k8s-scale` only check non-emptiness via `${1:?...}`. "`./fc.sh certs
3` already produces unpadded CNs" is plan §16 step 1, the first move of P2; a silent zero-cert run
there sends you debugging Envoy instead of your typo. **Fix:**
`[[ "$COUNT" =~ ^[1-9][0-9]*$ ]] || { echo "vehicle_count must be a positive integer" >&2; exit 2; }`
after :25, and the same guard on `n` in both scale branches plus A-304's upper bound.
**Verify:** `./tools/certs/make-ca.sh abc; echo $?` → 2 with a message.

### A-313 — the sim logs "injecting fault" for a fault it did not inject
`services/vehicle-sim/app/settings.py:34-36` + `fc.sh:119-123` + `app/model.py:126-131`

`fault: str` is unconstrained and `fc.sh fault` accepts any word. A typo (`./fc.sh fault
overheating`) makes `settings.fault != "none"` true, so `main.py:151-154` logs **"injecting
fault"** and sets `car.fault_active = True`, while `_apply_fault`, `_update_coolant` and `voltage`
all match on exact names and do nothing. §P4's exit criterion is "every alert kind fires on an
injected fault"; this is the failure mode that makes you debug the alert rules instead of the
spelling. **Fix:** `fault: Literal["none","overheat","weak_battery","dtc","flatline"] = "none"` so
pydantic fails fast and loudly, plus a `case` guard in `fc.sh:120`.
**Verify:** `./fc.sh fault overheating` exits 2; `SIM_FAULT=bogus python -m app.main` raises a
`ValidationError` naming the field.

### A-314 — `fc.sh fault` silently resets the fleet from 50 to 3
`fc.sh:121`

`SIM_FAULT="$kind" dc up -d --force-recreate vehicle-sim` recreates the service at its declared
`deploy.replicas: ${SIM_COUNT:-3}`, discarding any `--scale` set by `./fc.sh scale`. So
`./fc.sh scale 50 && ./fc.sh fault overheat` drops the fleet to 3 — the exact sequence a demo of
"50 cars, one overheating" uses. Nothing reports it and `verify` does not check the count (A-302).
**Fix:** `current=$(dc ps -q vehicle-sim | wc -l)` and pass
`--scale vehicle-sim="${current:-${SIM_COUNT:-3}}"`.
**Verify:** `./fc.sh scale 6 && ./fc.sh fault overheat && ./fc.sh ps | grep -c vehicle-sim` → 6.

### A-315 — `.dockerignore` omits the private-key directory and `secret.env`
`.dockerignore:8-23`

Excludes virtualenvs, `docs/`, `*.pdf`, `.env` and `deploy/fabric/kubeconfig*` — but **not**
`tools/certs/out/` (the local CA private key and every per-vehicle key) nor
`deploy/k8s/overlays/*/secret.env`. Since all five build contexts are the repo root, both are
uploaded to the daemon on every `./fc.sh up --build` and `k8s-build`. **I verified no key is baked
into a layer today:** the five Dockerfiles `COPY` only `libs/fc_common`, the service's
`requirements.txt`, the service's `app`, and web-ui's `nginx.conf`/`public` — there is no
`COPY . .` anywhere. The file's own comment ("nothing below is reachable from a build") is true
only by COPY discipline, and it reasons about *size*, not secrets. One future broad `COPY`, or one
`docker build --progress=plain` in a shared CI log, turns a 50-key directory into a published
layer. **Fix:** append `tools/certs/out/`, `deploy/k8s/overlays/*/secret.env`, `*.key`, `*.pem`,
`*.crt`, `*.srl` (mirroring `.gitignore:3-8`) and note they are excluded for secrecy, not size.
**Verify:** context size shrinks; `docker history --no-trunc` shows no key material.

### A-316 — keys are created world-readable and only tightened at the end
`tools/certs/make-ca.sh:43,50,79,92`

`openssl genrsa` writes at the prevailing umask (normally 0644) and only `chmod 600 ./*.key` at :92
fixes it, after every key exists. Under `set -e`, any `openssl` failure in the loop (:79-88) aborts
and leaves every key written so far permanently world-readable — a root CA private key at 0644.
Separately `chmod` is a near no-op on NTFS and `fc.sh`'s own header establishes Windows as the
primary dev platform, so the 600 is cosmetic there — worth stating rather than implying protection
it does not provide. **Fix:** `umask 077` immediately after :17 so every file is born 0600; keep the
final `chmod` as belt-and-braces and note the NTFS caveat. CI already copies to `$RUNNER_TEMP`
(`ci.yml:76-80`) so nothing downstream breaks.
**Verify:** `rm -rf tools/certs/out && ./tools/certs/make-ca.sh 2 && stat -c '%a %n'
tools/certs/out/*.key` → all 600; inject a mid-run failure and confirm already-written keys are 600.

### A-317 — web-ui is the only image that runs as root, and the only internet-facing one
`services/web-ui/Dockerfile:5-10` — **owning service: web-ui**

No `USER` directive, so the nginx master runs as root. The other four all drop to uid 10001.
`EXPOSE 8080` is already unprivileged, so nothing requires root. Blocks a namespace-wide
`runAsNonRoot: true`. **Fix:** switch to `nginxinc/nginx-unprivileged:1.27-alpine` (listens on 8080,
runs as 101), or keep `nginx:1.27-alpine` plus
`RUN chown -R nginx /var/cache/nginx /var/run && sed -i 's,/var/run/nginx.pid,/tmp/nginx.pid,'
/etc/nginx/nginx.conf` then `USER nginx`. Either way the `pid` path and `client_body_temp_path`
must land somewhere writable. **Verify:** `docker run --rm <img> id` prints a non-zero uid;
`curl localhost:8088/` still serves the grid and `/api/v1/vehicles` still proxies.

### A-318 — every base image is a floating tag, contradicting the repo's own stated discipline
all five `services/*/Dockerfile:2` (web-ui `:5`)

`python:3.12-slim` ×4 and `nginx:1.27-alpine`; also `nats:2.10-alpine` and
`envoyproxy/envoy:v1.32-latest`. This contradicts `fc.sh:44-45` ("Pinned on purpose. Bump these
deliberately rather than discovering a new version mid-debug") and undercuts the fabric overlay's
pinning: the app layer is reproducible, the OS and interpreter under it are not. A
`python:3.12-slim` respin can change OpenSSL and therefore TLS behaviour between two builds of the
same commit — in a project whose core property is a mutual-TLS handshake.
`timescale/timescaledb:2.17.2-pg16`, `grafana/grafana:11.4.0` and `postgres-exporter:v0.17.1` are
properly pinned, so the convention exists; these are the exceptions.
**Fix:** pin by digest (`FROM python:3.12-slim@sha256:<digest>`), same for nginx, nats and Envoy;
document the refresh command in `deploy/k8s/README.md`.
**Verify:** `grep -h '^FROM' services/*/Dockerfile` shows a digest on every line.

### A-319 — Dockerfile layer order defeats the dependency cache in all four Python services
`services/vehicle-sim/Dockerfile:7-11` (identically ingest-api, stream-processor, fleet-api)

Order is `COPY libs/fc_common` → install → `COPY requirements.txt` → install, so the
frequently-edited shared library sits *below* the expensive third-party install. Every edit to
`libs/fc_common` — touched by design whenever the wire contract moves — invalidates the
third-party layer in all four images and re-downloads fastapi/uvicorn/psycopg/httpx. That is the
dominant cost of `./fc.sh k8s-build` (a 5-service serial loop) and the CI `images` matrix.
**Fix:** swap the blocks; also hoist `RUN useradd … 10001` above the `COPY … ./app` lines. Pure
reordering, no behaviour change. **Verify:** build, `touch libs/fc_common/fc_common/models.py`,
rebuild — the `pip install -r requirements.txt` step reports `CACHED`.

### A-320 — CI never imports or executes a single service entrypoint
`.github/workflows/ci.yml:32-42`

Installs only `./libs/fc_common` and `pytest`, then runs the 62 unit tests. No linter, no type
checker, no integration tests, no secret scan (plan §7.3 explicitly schedules
`gitleaks`/`detect-secrets` for Stage 1), and — sharpest — `services/*/requirements.txt` is never
installed in the `test` job, so `httpx`, `fastapi`, `psycopg` and `nats-py` are absent and no test
can touch any `app/main.py`. A `SyntaxError`, a bad import, or a reintroduction of the httpx
`cert=`/`verify=` bug passes CI green and is published to GHCR by the `images` job, which builds
the images but never runs them. The one bug that cost an afternoon (plan §15) is guarded by a unit
test on `identity.py`; the module that *uses* it is untested and unimported.
**Fix:** (a) a smoke step in `images` after the build:
`docker run --rm --entrypoint python <tag> -c "import app.main"` for the four Python services;
(b) `ruff check .` + `ruff format --check .` with a minimal `[tool.ruff]` in a root
`pyproject.toml`; (c) `gitleaks` per §7.3; (d) the integration job from the gap analysis.
**Verify:** add `import nonexistent_module` to the top of `vehicle-sim/app/main.py` on a branch; CI
must fail.

### A-321 — `fc.sh psql` breaks in any non-TTY context, and leaks the password via argv
`fc.sh:125-128`

`dc exec` allocates a TTY by default, so `./fc.sh psql -c "SELECT ..."` fails with *"the input
device is not a TTY"* in a pipeline, a script, CI, or `fleetctl.py`. `README.md:72` documents
exactly that invocation. The identical bug was already found and fixed for `k8s-psql`, with a
comment explaining it (`fc.sh:340-351`); the Compose path never got the same treatment.
Secondarily, this branch passes `-e PGPASSWORD="$POSTGRES_PASSWORD"`, putting it in the
`docker compose` process's argv — readable via `ps aux` and landing in shell history — while
`k8s-verify:303-305` states the opposite policy for itself.
**Fix:** mirror the k8s branch — `dc exec -it` when `$# -eq 0`, else `dc exec -T` — and pass the
password through the container's own environment instead of `-e` (the service already receives all
three vars). **Verify:** `./fc.sh psql -c "SELECT 1" < /dev/null` prints 1; `./fc.sh psql` still
drops into a shell; `ps aux | grep PGPASSWORD` shows nothing during the call.

### A-322 — an unrecognised subcommand exits 0
`fc.sh:371-375`

`help|*)` prints the header and falls off the end of the `case`, exiting **0**. `./fc.sh nuk`,
`k8s-aply`, `verfiy` all "succeed". In a script or `Makefile` chain (everything delegates here) a
typo becomes a silent no-op that reads as a pass — the same failure shape as A-302.
**Fix:** split: `help) show_help ;;` and
`*) show_help >&2; echo "unknown command: $cmd" >&2; exit 2 ;;`.
**Verify:** `./fc.sh bogus; echo $?` → 2 on stderr; `./fc.sh help; echo $?` → 0.

### A-323 — `k8s-deps` is not re-runnable, contradicting the idempotency promise
`fc.sh:166-233`

Three concrete breaks. (1) `:175` `helm repo add jetstack …` exits non-zero if the repo exists
pointing at a different URL — no `--force-update` — and `set -e` aborts the subcommand.
(2) `:190-191` patches metrics-server with a JSON-Patch `add` to `/args/-`, appending
`--kubelet-insecure-tls` again on every run so the arg list grows unbounded. (3) KEDA is applied at
:181 with no `kubectl wait`, yet `k8s-up` (:359-365) runs `k8s-apply` immediately after — if the
`ScaledObject` CRD is not yet Established the apply fails with *"no matches for kind
ScaledObject"*, which reads like a manifest bug. cert-manager *does* get a wait (:169), so the
pattern is known. **Fix:** `helm repo add --force-update`; a strategic-merge patch setting the whole
`args` array; `kubectl wait --for=condition=Established crd/scaledobjects.keda.sh --timeout=120s`
plus `kubectl -n keda wait --for=condition=Available deploy --all --timeout=300s` after :181.
**Verify:** run `k8s-deps` twice; `kubectl -n kube-system get deploy metrics-server -o
jsonpath='{..args}'` contains the flag exactly once.

### A-324 — the documented test command cannot work on a fresh clone
`README.md:65` + `fc.sh:157-159`

`./fc.sh test` runs `python -m pytest tests/ -v` and nothing in the repo installs its dependencies:
no root `pyproject.toml`, no `requirements-dev.txt`, no `tox.ini`. On a fresh clone it fails with
`ModuleNotFoundError: No module named 'fc_common'`. `ci.yml:37-39` knows the answer
(`pip install ./libs/fc_common pytest`) but that knowledge lives only in the workflow — a reviewer
or grader following the README cannot run the suite.
**Fix:** a root `pyproject.toml` with a `dev` extra, or a `requirements-dev.txt` containing `pytest`
and `-e ./libs/fc_common`; have `fc.sh test` install from it (or check and advise), and have
`ci.yml` install from the same file so the two cannot drift.
**Verify:** in a fresh venv, `git clone && ./fc.sh test` → 62 passed.

### A-325 — the sim's metrics are exported and collected by nothing
`services/vehicle-sim/app/main.py:31-34` + `deploy/compose/docker-compose.yml:105-125`

Four Prometheus metrics are defined and `main.py:51-52` states their purpose: *"count it so the
loss is visible in Grafana rather than silent."* There is **no Prometheus server and no scrape
configuration anywhere in the repo** (no `scrape_configs`, no `ServiceMonitor`, no
`prometheus.io/scrape`; Grafana's only datasource is Postgres). Under Compose port 9101 is not even
published. `sim_readings_dropped_total` is the only signal distinguishing "the fleet is healthy"
from "we are quietly discarding 20,000 readings per car" (A-306, A-311), and it is unobservable in
both environments — most pointedly in Compose, which is where store-and-forward is actually
exercised. §9 names these exact metrics and says "build this in Stage 0, not at the end".
*(B3 owns cross-cutting observability; this is scoped to the sim's own counters and the false
comment.)* **Fix:** minimum viable — add a `prometheus` service to Compose scraping `ingest:9090`,
`processor:9100`, `vehicle-sim:9101` (via `dns_sd_configs` `type: A` for the scaled replicas), add
it as a Grafana datasource, and put the counter on a Pipeline Health panel. Until then, correct the
comment at :51 to say exported-but-not-collected.
**Verify:** `curl localhost:9090/api/v1/query?query=sim_readings_dropped_total` returns a series
after a forced overflow (`SIM_BUFFER_MAX_READINGS=50` with ingest paused).

### A-326 — side-effecting properties make the physical model a random walk
`services/vehicle-sim/app/model.py:161-170`

`throttle` is a `@property` that draws a fresh random number on **every access**, and
`engine_load` (:170) reads `self.throttle` a second time — so `sample()` (:181-182) reports
`throttle_pos` and `engine_load` from two *independent* draws. **Measured over 3,000 samples:
`corr(throttle_pos, engine_load) = 0.852`** instead of the 1.000 the affine relation
`load = 1.15·throttle + 18` implies. `rpm` and `voltage` have the same shape (two reads of
`car.rpm` 30 s into a run gave 2702.8 and 2773.6). The module's opening premise is that a random
walk "would make every dashboard meaningless"; this is a random walk hiding inside the model. On
the Vehicle Detail panel throttle and engine load visibly fail to track, and any future code
reading `car.rpm` twice silently gets two answers for one instant.
**Fix:** compute the stochastic terms once per `step()` into plain fields (`self._throttle`,
`self._rpm_noise`, `self._v_noise`) and have the properties read those, so the whole sample is one
coherent observation.
**Verify:** assert `abs(s["engine_load"] - min(100.0, 1.15*s["throttle_pos"] + (18 if running else
0))) < 0.2` for every sample of a 1-hour run, and that `car.rpm == car.rpm`.

## LOW

- **A-327** `main.py:163-177` — `flush` is reachable only inside `if pending:`. With the `flatline`
  fault, `model.py:174-176` returns `{}` forever, so `pending` is permanently empty and flush is
  **never called again** — anything already buffered is stranded until shutdown and `BUFFERED`
  freezes. Checked and good news: because `if pending:` guards `add` too, flatline cannot produce
  an empty `readings: []` batch, so it does **not** trip `Field(min_length=1)` — the fault does not
  hard-fail the sim with a 400 loop. Fix: hoist the flush out of the `if`. (A-305 subsumes this.)
- **A-328** `settings.py:25` / `main.py:131,193-194` — three unguarded startup hazards:
  `sample_hz` has no lower bound so `SIM_SAMPLE_HZ=0` is a `ZeroDivisionError` crash-loop;
  `max_readings_per_batch > 500` guarantees a permanent 413 → every batch dropped;
  `loop.add_signal_handler` raises `NotImplementedError` on Windows — the repo's own primary dev
  platform — so the sim cannot be run natively for debugging. Fix: pydantic `Field` constraints
  plus a `signal.signal` fallback.
- **A-329** `model.py:139-151` — the RPM curve is discontinuous at the 3 km/h gate (770–830 below,
  ~1530 at 3.0 km/h: a 700-rpm step inside one 1 Hz sample, and the band 830–1200 never occurs);
  `fuel_level` falls only 85.0 → 81.6 over four simulated hours (≈100 driving hours per tank, so
  the gauge is a flat line); `engine_load` reports 0–3.45% with the engine off. §6.5's acceptance
  criterion is literally "Grafana panels should look like a car". Fix: blend idle into gear 1 over
  0–10 km/h; raise the burn coefficients ~20× and refuel below 5%; return 0.0 for
  `engine_load`/`throttle` when not running.
- **A-330** `.github/workflows/ci.yml:10-14, 21-23, 93, 136-138` — (a) `push: branches: ["**"]`
  *and* `pull_request:` with different concurrency groups runs every PR-branch push twice with
  neither cancelling the other, against the file's own "under ten minutes" header; (b) no top-level
  `permissions:` block, so `test` and `manifests` inherit the default token scope; (c) actions
  pinned by floating major tag and the Envoy validator uses rolling `v1.32-latest`, so the
  config-validation gate drifts; (d) `type=gha` cache with no `scope:` across a 5-service matrix,
  so the builds evict each other. Fix: `push: branches: [main]` + tags; top-level
  `permissions: contents: read`; pin actions by SHA and Envoy by digest; `scope: ${{ matrix.service }}`.
  **Noted clean:** every `${{ }}` interpolation checked for script injection — only
  `github.repository_owner`, `github.ref`, `github.actor`, `matrix.service` and
  `steps.meta.outputs.*`, all trusted or from a fixed list; no `github.event.*` title/body/`head_ref`
  reaches a `run:`. The `images` `if:` correctly gates on push + branch, and the trigger is
  `pull_request` (not `pull_request_target`), so a fork PR cannot obtain `packages: write`. The
  `latest` tag is safe w.r.t. the overlays: both pin `newTag: dev` and nothing in `deploy/`
  references `:latest`. **However** `newTag: dev` in the *fabric* overlay contradicts
  `ci.yml:120-122`'s claim that the overlay pins to a SHA tag — flagged for Agent C.
- **A-331** `.gitattributes:13-24` — enumerates extensions rather than declaring a default, after a
  header explaining at length how expensive a stray CRLF is to diagnose. Not covered: `*.conf`
  (both nginx configs), `*.json` (Grafana dashboards, the Keycloak realm), `*.py`, and anything
  added later. Fix: `* text=auto eol=lf` as the first rule, keep the list as documentation, add
  `*.conf` and `*.json`, then `git add --renormalize .` once.
- **A-332** `tests/unit/conftest.py:12` — `from conftest import import_service` works only because
  pytest's default `prepend` import mode puts the test file's directory on `sys.path`. No root
  `pyproject.toml`/`pytest.ini` pins `--import-mode`, `testpaths` or `--strict-markers`, so under
  `--import-mode=importlib` these imports break, and with `tests/integration/` arriving later there
  will be two `conftest.py` and no configured rootdir. Fix: root `[tool.pytest.ini_options]` with
  `testpaths`, `addopts`, `pythonpath`.
- **A-333** `fc.sh:74-78` — (a) `.env` is sourced with bash `.` while `docker compose --env-file`
  parses the same file with *its own* parser, so a value containing `#`, a space, a quote or
  `$(...)` is interpreted differently by the two — and `$(...)` in `.env` executes; (b) the
  `cp .env.example .env` runs on **every** invocation including `help` and `test`, so a
  read-only-looking command mutates the working tree; (c) with `set -u`, a `.env` predating a new
  variable fails later with a bare `unbound variable` pointing at an `echo` rather than the cause.
  Fix: gate the copy on the subcommands that need it; after sourcing, assert the required keys with
  a message naming `.env.example`.
- **A-334** `tools/certs/make-ca.sh:31` — `DAYS_LEAF=1` correctly matches the 24 h cert story in
  §7.2, but under Compose **nothing renews them**: `make-ca.sh` is invoked only manually and the
  sim's `cert_stamp()` watcher detects a swap but cannot cause one. A Compose stack left running
  overnight starts failing every handshake, and §15 records that this failure surfaces as an
  **empty** error string. In-cluster this is fine (cert-manager-csi-driver). Fix: document the
  one-line remedy in README, consider a `certs-renew` subcommand (the root-CA reuse guard at
  :39-46 already makes that safe), or raise `DAYS_LEAF` to 7 for the Compose path with a comment
  that the cluster path is the real 24 h test.
- **A-335** `deploy/compose/docker-compose.yml:105-125` — `vehicle-sim` declares no
  `deploy.resources`, nor does any other Compose service, while the k8s manifest *does* size the
  sim (`vehicle-sim.yaml:100-107`, with the comment "50 of these is 1.25 cores and 3.2Gi — which is
  why the sims are sized before the fleet is scaled, not after"). `./fc.sh scale 50` on a laptop is
  therefore unbounded, and with an in-memory buffer (A-306) RSS grows with outage length. The lesson
  has been learned once and applied in only one environment. Fix: add matching limits to Compose.

## ACCEPTED-RISK

### A-336 — ESCALATE to MEDIUM: anonymous-Admin Grafana published on all host interfaces
`deploy/compose/docker-compose.yml:174-176` + `:189`

The anonymous part is documented in §3/§7 and `README.md:177-178` as deliberate, remediated in P3;
I accept it. What is **not** documented is the pairing with `ports: ["${GRAFANA_PORT:-3000}:3000"]`,
which publishes an anonymous-**Admin** Grafana on every host interface. Grafana Admin includes
datasource editing, and the Postgres datasource carries `FC_DB_USER`/`FC_DB_PASSWORD` (:186-188),
so an anonymous visitor on the LAN can run arbitrary SQL against the fleet database through the
datasource query proxy. The plan's justification for the cluster case is explicit and sound ("the
cluster is reachable only through the SSH bastion tunnel"); **no equivalent boundary exists for
Compose**, where the only barrier is the laptop firewall. Cheaper fix the plan does not consider:
bind to loopback (`"127.0.0.1:${GRAFANA_PORT:-3000}:3000"`) — one line, preserves the exit criterion
exactly, does not wait for P3. Same remedy as A-301; filed separately because this one is a
*documented* risk whose documented remediation is both late and aimed at the wrong layer.
**Verify:** from a second machine, `curl http://<laptop-ip>:3000/grafana/api/datasources` returns a
full datasource list including the DB user before the change, nothing after.

### A-337 — `INGEST_ALLOW_INSECURE_IDENTITY=true` with plaintext HTTP under Compose
`deploy/compose/docker-compose.yml:72` and `:112`

Documented at §16 and `README.md:173-176`, remediated by §16 steps 2-4, and the sim side genuinely
needs no code change — `identity.py:82-90` already branches only on whether a certificate was
supplied. The remediation looks sufficient and the sequencing (cluster first, Compose second) is
defensible given Stage 2 already proved the mTLS path. One gap to track rather than escalate: step 4
says per-vehicle certs "replace the shared-volume ordinal claim", which is only true if
`SIM_VEHICLE_ID` is also set per replica — Compose cannot do that from one service definition, so
the claim mechanism and its lease defect (A-303) will still be load-bearing, and will then be
load-bearing for *certificate* correctness rather than just naming. **Fix A-303 before, not after,
§16 step 4.**

### A-338 — dropping a batch on 400/403/413 is correct policy, correctly implemented
`services/vehicle-sim/app/main.py:95-107`

Exactly what §6.5 prescribes ("On 400, drop the batch and increment a counter… retrying a malformed
batch forever is a poison-pill livelock"), and faithful: the whole chunk is dropped, `DROPPED` is
labelled by status, the detail is logged truncated to 200 chars. The accepted consequence — that
ingest's whole-batch rejection turns one bad reading into 500 lost ones — is stated in the plan and
is the right call for a controlled fleet. Not escalating the policy, but two things make it riskier
than the plan assumes and both are cheap: (a) the counter is unobservable (A-325), so a sim stuck
dropping every batch on a 413 — the exact outcome of `SIM_MAX_READINGS_PER_BATCH > 500` — is
indistinguishable from a healthy one; (b) a 403 is dropped with no behavioural change, so a revoked
or mismatched certificate silently discards 100% of a vehicle's data at full rate forever rather
than backing off or exiting. Suggest treating a *sustained* 403 as fatal (exit after N consecutive,
so the orchestrator surfaces it).

### A-339 — ESCALATE the gate, not the gap: `make test` cannot test the matrix it gates
`tests/unit/` vs plan §4 and §8.2

The plan declares `tests/{unit,integration,load}/` and §8.2 commits to a testcontainers integration
suite covering the §8.1 contract matrix, with "CI runs unit + integration on every push". Only
`tests/unit/` exists; `tests/integration/` and `tests/load/` are absent from both index and working
tree. `README.md:111` is honest about this and the §8.1 matrix *has* been verified manually against
both environments (§14, §15) — a staging decision, not negligence. **Escalating the gate:** §3's
Stage 1 exit criterion is "`make test` is green; … every row in the API contract test matrix (§8)
passes", and `make test` runs only the unit suite (`Makefile:14` → `fc.sh:157-159`). As written the
criterion is satisfiable today by a command that cannot test any row of the matrix. Either make
`make test` run the integration suite (and let it fail until it exists), or rewrite the criterion to
name the manual evidence. **A criterion whose named command cannot fail is not a criterion.**

## Test coverage gap analysis — prioritised

62 tests, all unit, all fast, no containers. They cover the wire contract, both identity modules and
the fleet-scope predicate — and keeping `identity.py` free of heavy imports so CI needs only
`fc_common` + `pytest` is genuinely good design. Untested: every `main.py`, the whole
stream-processor, all SQL, the rollup, the ingest HTTP contract, and `fc.sh`.

1. **`Forwarder` unit tests with a stub transport** (`vehicle-sim/app/main.py:39-119`). Highest
   value per hour in the repo: no containers, no network, ~60 lines with `httpx.MockTransport`.
   Assert 202 drains and resets `backoff`; 400/403/413 drop the chunk and increment `DROPPED` with
   the right label; 429/503/5xx re-queue **in original order** and honour `Retry-After`; a
   connection error re-queues; overflow evicts the *oldest* and counts it. Catches **A-310**,
   **A-311**, and locks in the correct-but-fragile `extendleft(reversed(chunk))` ordering.
2. **Ingest HTTP contract matrix (§8.1)** against the ASGI app via `httpx.ASGITransport` with a
   stubbed NATS publisher — 202, 400 (bad value / malformed JSON / extra field), 413 at 501
   readings, 403 on `vehicle_id ≠ CN`, 503 + `Retry-After`. Eight of ten rows need no containers.
   This is the plan's own named acceptance criterion and what **A-339** says is ungated.
3. **Sim-output ↔ contract round-trip property test.** Drive `Vehicle` for N simulated hours across
   all five faults and push every `sample()` through `TelemetryBatch.model_validate`. **I ran this
   during review (4 h × 6 vehicles × 5 faults): no value escapes its J1979 bounds today** — closest
   approach is `coolant_temp` peaking at 136.6 against a 215 ceiling under the overheat fault — so
   the "400 the sim treats as retryable and loops on forever" failure **does not exist**. The
   test's value is locking that in: it fails the day someone raises the overheat `target` past 215,
   adds a metric not in `METRICS`, or lets a noise term walk `fuel_level` negative. Pair with the
   affine invariant to catch **A-326**.
4. **Processor idempotency and poison-message behaviour** (testcontainers). Publish a batch twice
   with the same `Nats-Msg-Id`, kill the processor mid-batch, assert zero duplicate rows; then
   publish for an **unseeded** `vehicle_id` and assert it is terminated with a counter rather than
   nak-looped. Catches **A-304**. This is the plan's G1 claim, currently evidenced only by manual
   runs recorded in §14/§15.
5. **Identity-claim lease tests.** N processes racing for ordinals on one directory → N distinct
   IDs; SIGKILL a holder and assert its ordinal is reclaimable after the lease expires; a restarted
   process with the same hostname reclaims **its own** ordinal; exactly `max_vehicles` claimable.
   Catches **A-303** — note the existing `test_exhausting_the_fleet_fails_loudly` asserts the
   *symptom* of the leak is loud while never testing that the leak is recoverable.
6. **Rollup SQL over fixture series** (Timescale container, no app code). §8.2 names "trip
   segmentation over fixture series" explicitly. A known 1 Hz series with two ≥180 s `rpm = 0` gaps
   → three trips with correct `distance_km`; sustained-overheat opens exactly one alert at 30 s and
   re-running is idempotent; auto-close after 5 minutes absent. Zero coverage today for the most
   logic-dense SQL in the project.
7. **CI image smoke test** — three lines, catches **A-320**.
8. **`fc.sh verify` exit-code test** once A-302 is fixed — empty readings → non-zero, healthy → zero.
   Makes `verify` usable as the gate it claims to be.
9. **Cross-environment default consistency test** — parse `docker-compose.yml`, the base manifests
   and each `Settings` class and assert the defaults agree for every shared knob. Catches **A-307**
   and the whole class §4 rule 2 exists to prevent.
10. **Chaos scripts as assertions** (§8.2, Stage 1) — `pause nats` → sims buffer and backfill
    *completely*; `kill processor` → lag drains with no duplicate rows; `kill timescaledb` →
    processor nacks and JetStream retains. Catches **A-305**, which no unit test will surface
    because it is a scheduling defect, not a logic one.

## Coverage

Reviewed in full: all four `vehicle-sim/app/*.py`, its Dockerfile and requirements; all five
`services/*/Dockerfile`; all five `tests/unit/*.py`; `fc.sh` (all 376 lines, every subcommand);
`Makefile`; `tools/certs/make-ca.sh`; `deploy/compose/docker-compose.yml`;
`.github/workflows/ci.yml`; `.dockerignore`; `.env.example`; `.gitignore`; `.gitattributes`;
`README.md`.

Verified empirically (read-only): baseline 62 passed reproduced; the drive-cycle model driven
4 simulated hours × 6 vehicles × 5 faults with every emitted value range-checked against `METRICS`
(all in range — see gap #3); `corr(throttle_pos, engine_load) = 0.852` over 3,000 samples (A-326);
`git ls-files -s`/`--eol` confirming exec bits and LF on both shell scripts (clean); absence of
`tests/integration`, `tests/load`, any root `pyproject.toml`/`pytest.ini`/dev-requirements, any
`.claim` reaper, and any Prometheus scrape config, all by index search.

Could not assess: `ruff`, `mypy`, `shellcheck`, `pip-audit`, `trivy` all absent — the shell review is
a manual pass at shellcheck level and the Dockerfile review is manual in place of `trivy`/`hadolint`;
CVE status for `httpx==0.28.1`/`prometheus-client==0.21.1` unverified. Nothing executed against
Docker, Kubernetes or FABRIC: no `fc.sh` subcommand, no `docker build`, no `docker compose`, no
`kubectl`, and `make-ca.sh` reviewed but **deliberately not run** (it would reissue the existing
local CA leaves) — so its runtime behaviour, including the `seq 0 -1` silent-zero-cert path in
A-312, is derived from reading the script and bash arithmetic semantics rather than observed.
`tools/certs/out/` never read. Local interpreter is 3.14.3 against the services' 3.12, so the test
baseline and the model simulation are not CI-identical; no finding depends on a version-specific
behaviour.
