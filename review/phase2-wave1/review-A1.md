# review-A1 — Phase 2 re-review of F1 (ingest boundary, fc_common, Envoy)

Reviewer **A1**, read-only. Scope: the nine findings assigned to me. A-101 (A2's) and B-110
(B2's) are in my files but not my rulings — objections are recorded at the end, no verdict.

Reviewed the **diff**, not the report: `git diff -- services/ingest-api libs/fc_common
deploy/envoy/envoy.yaml tests/unit/test_models.py` plus untracked `tests/unit/test_ingest_contract.py`
and `tests/unit/test_envoy_config.py`, then re-derived every load-bearing claim myself.

## Verdicts

| Finding | Verdict |
|---|---|
| A-001 batch_id charset + stream header posture | **APPROVE** (one flagged decision) |
| A-002 vehicle_id charset, `.` excluded | **APPROVE** |
| A-003 body cap / `--limit-concurrency` / Envoy timeouts + Buffer | **CHANGES REQUESTED** |
| A-004 `ts` window + the test reversal | **APPROVE** |
| A-006 `DiscardPolicy.NEW` + `ingest_batch_bytes` + stream gauges | **APPROVE** (one flagged decision) |
| A-008 background connect, `/readyz` decoupled, 2 self-found bugs | **CHANGES REQUESTED** |
| A-011 edge caps on the internet-facing listener | **CHANGES REQUESTED** |
| A-012 access logs at the write boundary | **CHANGES REQUESTED** |
| A-014 `dtcs` cap | **APPROVE** |

Baseline reproduced before claiming anything (inventory §3): host `python -m pytest tests/ -q -ra`
→ **300 passed, 5 skipped** (baseline was 62; the suite has grown across all fixers). Guardrails
honoured: no FABRIC, no `fablib`, no `.venv-fabric`, no `kubectl`, no `KUBECONFIG`, read-only git,
nothing installed on the host, **`tools/certs/make-ca.sh` not run**, and `tools/certs/out/` never
read — every Envoy run below uses throwaway material generated inside an ephemeral `--rm`
container.

---

## The CI skip gap — resolved, these tests do execute

`test_ingest_contract.py` is `importorskip`-gated on `fastapi`, `nats`, `prometheus_client`;
`test_envoy_config.py` on `yaml`. On this host all four are absent, so both files skip:

```
$ python -m pytest tests/ -q -ra
SKIPPED [1] tests\unit\test_envoy_config.py:23: install requirements-dev.txt (pyyaml)
SKIPPED [1] tests\unit\test_ingest_contract.py:38: install requirements-dev.txt
300 passed, 5 skipped in 2.95s
```

F4's lever closes it. `requirements-dev.txt` pulls `-r services/ingest-api/requirements.txt`
(`fastapi==0.115.6`, `uvicorn[standard]==0.34.0`, `nats-py==2.9.0`, `prometheus-client==0.21.1`)
plus `PyYAML==6.0.2`, and `.github/workflows/ci.yml`'s Install step is now
`pip install -r requirements-dev.txt` with `pytest tests/ -v -ra`. All four gates resolve, so
**both files run in CI** — this is coverage, not decoration. Two notes for the lead:

- The `-ra` plus F4's "the suite is expected to skip nothing here" comment is slightly untrue as
  landed: `test_rollup_sql.py` (no driver, by design) and `test_rollup_statements.py` still skip, so
  a reader following that comment will chase two non-regressions. Cosmetic, F4's file.
- Verified the two files actually pass against the **pinned** dependencies, not the host's, by
  running them in the ingest image with the repo mounted (F1's method, independently repeated):

```
$ docker run --rm -v <repo>:/src -w /src -e PYTHONPATH=/src/libs/fc_common \
    --entrypoint sh fleetcontroller-ingest:latest -c 'pip install --user -q pytest; \
    python -m pytest tests/unit/test_ingest_contract.py tests/unit/test_envoy_config.py \
                     tests/unit/test_models.py -q -ra'
101 passed in 1.10s
```

---

## A-001 — APPROVE

**What I checked.** `BATCH_ID_PATTERN = r"^[A-Za-z0-9_-]+$"` applied at `models.py:109` alongside
the existing length bounds; `allow_rollup_hdrs=False` / `deny_purge=True` stated in
`_stream_config()` (`main.py:105-106`); the model-level parametrisation in `test_models.py:130-150`
and the HTTP-level pair in `test_ingest_contract.py:292-314`.

**The mechanism, finally confirmed.** Phase 1 could not import `nats`, so A-001 stood on
input-validation grounds. From inside the pinned image:

```
$ docker run --rm --entrypoint python fleetcontroller-ingest:latest -c '...'
nats-py 2.9.0
  allow_rollup_hdrs          in StreamConfig: True
  deny_purge                 in StreamConfig: True
  discard                    in StreamConfig: True
DiscardPolicy.NEW = DiscardPolicy.NEW | OLD = DiscardPolicy.OLD
as_dict: max_age 86400000000000 | dupe 120000000000 | rollup False | deny_purge True
--- Client._send_publish ---
['key = k.strip()', "hdr.extend(b': ')", 'value = v.strip()', 'hdr.extend(value.encode())',
 'hdr.extend(_CRLF_)']
```

`value.strip()` then a raw `hdr.extend(value.encode())` with no escaping: an embedded CRLF in
`Nats-Msg-Id` **does** inject header lines. A-001 was real, the charset is the right remedy, and
both posture fields exist and serialise in 2.9.0 — the belt-and-braces is not a no-op.

**Do the tests exercise the defect?** Yes, at both layers and in both directions. `test_models.py`
uses *real* CRLF (`"AAAAAAAA\r\nNats-Rollup: all"`, `"AAAAAAAA\r\nNats-Expected-Last-Sequence: 1"`,
NUL, space, `"AAAAAAAA: oops"`), plus the trailing-`\n` case that pins rust-regex `$` semantics —
a genuinely thoughtful case, since `regex_engine="python-re"` would silently reopen that half. The
accept-list (`uuid4().hex`, a ULID, `a-b_c-d_1`) stops the pattern being over-tightened.
`test_ingest_contract.py:292` is the stronger one: it splices the JSON escape `\r\n` into the raw
body so `json.loads` produces real CRLF before the model sees it, and asserts `js.published == []`.

**One thing it cannot distinguish** (note, not a change): because `\` is itself outside the
charset, that HTTP-level test passes whether or not the JSON escape is decoded. The real-CRLF
discrimination lives in `test_models.py`, which is enough.

**Flagged decision for the lead — `deny_purge=True` is a one-way door.** `nats-server` refuses an
update that turns `DenyPurge` from true back to false (the `ocfg.DenyPurge && !cfg.DenyPurge`
guard in stream update). Two consequences the comment at `main.py:99-106` does not mention:

1. Once any environment has run this code, `nats stream purge TELEMETRY` is gone for good — and
   purge is the operator's big hammer for exactly the state A-006 now makes reachable (stream at
   `max_bytes`, ingest 503ing). The survivable recoveries become "raise `max_bytes`" (works,
   updatable — though A-009 means the next ingest rollout reverts it) or "delete and recreate the
   stream".
2. If anyone ever *reverts* that line to `deny_purge=False`, `_declare()`'s
   `except Exception: update_stream(config)` gets a server rejection with no second fallback, so
   `_connect_jetstream()` raises forever and ingest answers 503 permanently with one WARNING line
   as the only clue.

I asked for `deny_purge=True` in Phase 1 and I still want it; I did not foresee the interaction
with `discard: new`. **Not verified here** — no broker was available (no `nats` CLI image, and
standing up a server plus a client needed either a new docker network or host networking, both
avoided under guardrail 4). Cheap mitigation: say "one-way door" in the comment and in REPORT.md §6.

## A-002 — APPROVE

**What I checked.** `VEHICLE_ID_PATTERN = r"^[A-Za-z0-9][A-Za-z0-9_-]*$"` at `models.py:68`, applied
at `:130`; the tightening against the whole repo; the inverted test; the device-side consequence.

**Nothing produces a dotted `vehicle_id`.** Grepped `*.py|*.sql|*.yaml|*.yml|*.js|*.sh|*.conf`
across the repo (excluding `.venv-fabric` and `.git`): every producer and every issuer mints
`sim-car-N`. The three that matter —
`tools/certs/make-ca.sh:102,108` (`id="sim-car-$i"`, `-subj "/O=FleetController/OU=vehicles/CN=$id"`),
`db/migrations/003_vehicle_ids_ordinal.sql:21` (`format('sim-car-%s', n)`), and
plan §640's `csi.cert-manager.io/common-name: ${POD_NAME}` against a StatefulSet named `sim-car` —
cannot emit a dot. The one dotted literal anywhere near this is `services/web-ui/nginx.conf:86`'s
comment about `/#/vehicle/sim-car-3`, which is a route, not an id. The lead's approval on the
fixer's analysis was warranted; I reach the same conclusion independently.

**The inverted test is right.** `test_vehicle_id_rejects_subject_metacharacters` covers the
subject-shift (`"a b"`, `"sim-car-0 reply-to"`), the full command injection
(`"sim-car-0\r\nPUB TELEMETRY.other 0\r\n\r\n"`), the trailing newline, both wildcards (`*`, `>`),
the new dot cases (`"sim.car.0.extra"`, `"a.b_c-d"`, `".."`), empty, and `-leading-dash`; the
accept-list pins `sim-car-0`, `sim-car-49`, `A0`, `a_b-c`. `test_ingest_contract.py:317` sets the
**CN to the same malicious value** so the request reaches model validation — without that it would
pass as a 403 for the wrong reason. That detail is the difference between a test and a decoration.

**No new livelock.** `vehicle-sim/app/main.py:206-226`: `429/503/>=500` requeue and back off;
everything else is dropped with `DROPPED{reason="http_400"}`. So the narrowed contract costs a
counted drop, not a poison-pill retry loop. Same reasoning covers A-004's and A-014's new 400s.

**Residual, unchanged:** `identity.py` still does not validate the CN against this pattern (A-015,
not in this wave). The effect of the tightening is that a dotted CN would now produce a loud 400
instead of a silent publish to a non-matching subject — the right failure direction.

## A-003 — CHANGES REQUESTED

The body cap itself is correct and I verified the central claim harder than the fixer did. The
blocker is the sizing of `--limit-concurrency` against the proxy in front of it.

**The central claim — 413 without the body being read — holds, and the ASGI substitute is
adequate.** I accept the deviation from my Coverage section. `TestClient` genuinely cannot express
"count `receive()` calls" or a multi-chunk body, and `httpx` is not an ingest dependency, so a
TestClient test could not run in the service's own image. `test_oversized_content_length_is_413_
before_the_body_is_read` asserts `receives == 0`, which is the strongest available statement of the
claim at that layer, and the chunked test asserts `receives < total` (abandoned mid-stream, not
drained). But the ASGI layer cannot speak for the *server*, so I checked the two things it leaves
open, inside the pinned image:

```
uvicorn/protocols/http/httptools_impl.py:298
  def on_body(self, body: bytes) -> None:
      if (self.parser.should_upgrade() and self._should_upgrade()) or self.cycle.response_complete:
          return
      self.cycle.body += body
      if len(self.cycle.body) > HIGH_WATER_LIMIT:
          self.flow.pause_reading()
```

So post-response body bytes are **discarded, not accumulated**, and pre-response accumulation is
flow-controlled at 64 KiB. The memory claim is sound at the server layer too. Then the real CMD,
booted with NATS unreachable:

```
80MB CL, 0 body bytes -> b'HTTP/1.1 413 Request Entity Too Large' after 0.000s
metric: ingest_requests_total{status="413"} 1.0
```

**Envoy's half works behaviourally** — real Envoy v1.32, throwaway certs, valid client cert,
1.5 MiB actually streamed:

```
HTTP/1.1 413 Payload Too Large
{"status":413,"bytes_received":1171359,"duration_ms":2,"path":"/v1/telemetry",
 "cert_subject":"CN=sim-car-0,OU=vehicles,O=Throwaway","response_flags":"-", ...}
```

One correction to the fixer's framing, no change required: Envoy's Buffer filter does **not**
short-circuit on a declared `Content-Length`. The same request with `Content-Length: 83886080` and
zero body bytes sent got `HTTP/1.1 408 Request Timeout` at 10.0 s (`request_timeout` doing its job)
rather than a 413. So the Content-Length rejection exists only in the app; Envoy caps accumulated
bytes. The defence is intact — the app's check is the one that bounds the app's memory — but
"stop an oversized body at the proxy" is accumulation-based, which matters if anyone later relies
on the proxy for a fast reject.

**Also verified:** the exactly-at-cap test probes both off-by-ones (`length > max` and
`received > max`) and correctly expects the 400 to come from JSON parsing, not from size;
malformed `Content-Length` is a 400 with `receives == 0`; `max_body_bytes` default 1 MiB matches
NATS' `max_payload`; `BATCH_BYTES` buckets top out at the cap.

### Required change A-003/1 — `--limit-concurrency 32` is below the proxy's own cap, and it fails the probes

uvicorn's gate is not what the Dockerfile comment says. From the pinned image:

```
uvicorn/protocols/http/httptools_impl.py:264
  # Handle 503 responses when 'limit_concurrency' is exceeded.
  if self.limit_concurrency is not None and (
      len(self.connections) >= self.limit_concurrency or len(self.tasks) >= self.limit_concurrency
  ):
      app = service_unavailable
```

It trips on **open connections**, not only in-flight requests, and `service_unavailable`
(`flow_control.py:42`) returns a bare 503 to *every* new request on that server — including the
probes. The probes are `exec` + loopback (`deploy/k8s/base/ingest.yaml:158-171`), so they share
that same budget:

- readinessProbe `/readyz`, `periodSeconds: 5`, default `failureThreshold: 3` → **~15 s** of ≥32
  open connections makes the pod **NotReady**, which empties the NodePort's endpoint list and gets
  the device a **TCP reset** — precisely the failure mode A-008 was fixed to remove, now reachable
  by flood instead of by a NATS outage.
- livenessProbe `/healthz`, `periodSeconds: 10`, `failureThreshold: 3` → ~30 s restarts the
  container.

And the two caps are inverted: B-110 sets `max_connections: 64` / `max_requests: 64` on the
`ingest_api` cluster, so **Envoy will drive uvicorn past 32 before its own circuit breaker ever
trips**. Under overload the first thing that happens is not Envoy's clean 503/`UO` but uvicorn's
indiscriminate protocol-level 503 starving the probes.

**Required:** make the caps consistent, with explicit probe headroom —
`Envoy max_connections (and max_requests) < INGEST_LIMIT_CONCURRENCY − 2`. Concretely either drop
the cluster thresholds to `max_connections: 24` / `max_requests: 24` (Envoy sheds first, visibly,
with `response_flags: UO` in the access log that now exists), or raise
`INGEST_LIMIT_CONCURRENCY` to 96 and leave B-110 at 64. State the invariant in a comment next to
whichever number moves, because the two live in different files owned by different teams.

Mitigating, and why this is not a CRITICAL: `timeout_keep_alive` is 5 s, so idle connections are
reaped and the 503 state is transient after a burst; steady state is ~1-2 upstream connections
(12.5 req/s per pod at ~10 ms). The risk is abuse and incident load, not the demo.

## A-004 — APPROVE

**The bounds are what I intended**, and the fixer's reading of them is correct. `TS_MAX_AGE = 7
days`, `TS_MAX_SKEW = 5 minutes`, compared inclusively around a `now` read inside the validator —
i.e. exactly `now - 7d <= ts <= now + 5min`. Probed every boundary on the host against the real
model:

```
  reject  exactly -7d (lower bound)          <- see note
  reject  -7d -1s (just outside)
  reject  -7d -1min  (test case)
  ACCEPT  -7d +1s (just inside)
  ACCEPT  -6d23h   (test case)
  ACCEPT  +5min exactly (upper bound)
  reject  +5min +1s (just outside)
  reject  +6min    (test case)
  ACCEPT  +4min    (test case)
  reject  +8d / +73y / -56y
```

Note on row 1: "exactly −7d" is rejected only because the validator re-reads `now` microseconds
after the test computed it, so the value is already a hair outside. That is unobservable in
practice and is **why the exact bound cannot be a test case** — worth knowing before anyone
"fixes" it.

**The test reversal is correct.** Both replaced params were authoring errors, confirmed against
the live model: `{"minutes": -10}` is a 10-minute-old reading, which is **valid** (a past-only
bound of 7 days, not a ±5-minute symmetric window), so asserting rejection was wrong; and
`{"days": 6, "hours": 23}` is 6d23h in the **future**, correctly rejected, so asserting acceptance
was wrong. `TS_MAX_SKEW` is future-only, as the fixer says. `models.py` needed no change.

**The replacements probe the boundaries, not the interior.** `{"days": -7, "minutes": -1}` is 1
minute outside the past bound; `{"minutes": 6}` is 1 minute outside the future bound;
`{"minutes": 4}` is 1 minute inside it. None is flaky (the suite runs in 0.14 s). One is looser
than it needs to be: `{"days": -6, "hours": -23}` sits a full hour inside the past bound, where
`{"days": -7, "seconds": 1}` is 1 second inside and **does pass** (row 4 above). Optional
tightening, not a required change — the bound is probed from outside at one minute either way.

Also right: the whole file was converted to a relative `ts()` helper with a docstring explaining
why a literal would silently age out. That was necessary — the old `2026-10-27` literals are now
22 days stale and would have failed — and it is the kind of change that is easy to get wrong by
leaving one behind. None left behind; 60/60 pass.

**Accepted consequence, flagged for the record:** a clock-skewed device now gets a 400 on every
batch and drops 100% of its telemetry (`DROPPED{reason="http_400"}` plus an ingest `batch rejected`
INFO line naming the vehicle). That is the right trade against destroying the hypertable, and it is
diagnosable from logs, but the metric that would make it obvious is in the tier nothing scrapes
(A-A04).

## A-006 — APPROVE

`discard=DiscardPolicy.NEW` at `main.py:98`, `DiscardPolicy.NEW` confirmed present in nats-py 2.9.0
(above), and `update_stream` can change `discard` in place, so migration is free as Phase 1 said.
`ingest_batch_bytes` exists with buckets bracketing the real shape and is observed on the accept
path only (`main.py:434`); `jetstream_stream_bytes` / `jetstream_stream_messages` are polled from
`stream_info()` by the maintainer every 10 s, which is the signal whose absence made P-2
unobservable. `_refresh_stream_gauges(js)` takes the handle rather than the global — a real
hardening, since the maintainer's own reconnect path can clear it between check and use.

**Tests exercise the posture, not the happy path:** `test_the_stream_refuses_new_messages_rather_
than_deleting_unacked_ones` would fail on a revert to `OLD`; `test_stream_gauges_come_from_stream_
info` drives the function with a stub reporting 4096/17 and reads the values back out of the
registry. The 503 path the policy depends on is covered twice
(`test_a_failing_publish_is_503_with_retry_after`, and the startup case) and I confirmed
`Retry-After: 5` is on both.

**One vacuous assertion** (note): `assert not getattr(config, "discard_new_per_subject", False)`
can never fail — nats-py 2.9.0's `StreamConfig` has no such field at all (verified: `ABSENT`), so
the guard is a no-op until a future nats-py adds it. Harmless, and arguably the point of writing it
with `getattr`; just do not count it as coverage.

**Flagged:** the `deny_purge` one-way door under A-001 is really an A-006 problem, because
`discard: new` is what makes "stream full, ingest 503ing" a steady state an operator has to get out
of. Decide there, not here.

**Not re-litigated:** `local_ratelimit`'s omission. The fixer's arithmetic is correct and better
sourced than my finding's — `batch_seconds = 2.0` → 0.5 req/s per vehicle → 12.5 req/s per pod at
50 vehicles, against which my suggested 2 req/s bucket was 6× *below* legitimate load. My burst
figure of 30 was also stale (F4's `max_batches_per_flush: 4`). Accept as written; it belongs in
REPORT.md §6 exactly as the fixer proposes.

## A-008 — CHANGES REQUESTED

The substance is fixed, both self-found bugs are real, and the loop cannot spin. Two gaps, both
cheap.

**(a) is resolved, and I verified the premise it rested on.** Real CMD, NATS refused:

```
{"msg": "Application startup complete."}          <- previously never reached
healthz -> (200, b'{"status":"ok"}')
readyz  -> (200, b'{"status":"ok"}')
metric: ingest_nats_connected 0.0
```

The premise — `max_reconnect_attempts=-1` means the initial connect retries forever instead of
raising — is confirmed by what is *absent* from that run: no `jetstream unavailable; answering 503
until it returns` warning ever fired, only nats-py's own `ConnectionRefusedError` traceback, i.e.
`nats.connect()` never returned or raised. The maintainer sits inside that one await. Behaviour is
correct (serve, 503, gauge 0), but note the unit test
`test_the_app_serves_before_nats_is_reachable` monkeypatches `_connect_jetstream` to raise
immediately, so it proves "lifespan does not await the connect" structurally, not the
never-raises behaviour. The container run above is the behavioural evidence; it is worth keeping
in REPORT.md.

**(b) is resolved:** `/readyz` is unconditionally 200 with a docstring that explains the NodePort
reasoning, `ingest_nats_connected` carries the signal, and `test_readyz_is_ok_while_nats_is_down`
pins it. The `js is None → 503 + Retry-After` branch increments the counter, which was the whole
point (`assert counter("503") == before + 1`).

**Both claimed bugs are real.** From the pinned nats-py:

```
async def drain(self) -> None:
    if self.is_draining: return
    if self.is_closed: raise errors.ConnectionClosedError
    if self.is_connecting or self.is_reconnecting: raise errors.ConnectionReconnectingError
```

So the pre-fix unguarded `drain()` raises on a closed client *and* on a merely reconnecting one —
the latter is the common case (a rollout overlapping a NATS blip), which makes the bug more
reachable than the report claims. The new guard `if _nc is not None and _nc.is_connected` excludes
both states, and the `else` branch calls `close()`, which does not raise and is wrapped anyway.
Bug 2 is real as described: `_js` stayed non-`None`, so `if _js is None` never fired again and a
closed client was never replaced; `nats.NATS.is_closed` exists in 2.9.0 (verified).

**The reconnect path cannot spin.** `await asyncio.sleep(settings.nats_poll_seconds)` is the
unconditional last statement of the loop body, and every branch above it falls through:
`_drop_connection()` swallows its own exceptions, the connect failure is caught and logged, and
`asyncio.CancelledError` is re-raised in both handlers so cancellation still works. A successful
connect that immediately closes costs one 10 s sleep per cycle, not a hot loop. `test_the_
maintainer_replaces_a_closed_connection` genuinely exercises bug 2 — with `_js` non-`None` and a
closed `_nc` it asserts `close()` ran, a connect was attempted and `_js is None`; pre-fix,
`attempts` would be empty. That one is a real regression test.

### Required change A-008/1 — the drain guard has no test

The only test that reaches the shutdown branch (`test_the_app_serves_before_nats_is_reachable`) has
`_nc = None`, which takes the `else` path and passes against the **pre-fix** code too. Bug 1's fix
is therefore unverified by anything in CI, and it is the one that turns a clean SIGTERM into a
non-zero exit. **Required:** one test that enters `lifespan`'s `finally` with `_nc` set to a stub
whose `is_connected` is `False` and whose `drain()` raises, asserting shutdown completes without
propagating and that `close()` was called instead.

### Required change A-008/2 — bound nats-py's error logging during an outage

With NATS unreachable, `reconnect_time_wait=1` plus nats-py's default `error_cb`
(`_logger.error('nats: encountered error', exc_info=ex)`) emits **one full traceback per second,
per replica**, through our root JSON handler. Measured over a 12-second run:

```
--- 12s with NATS unreachable: log line counts ---
    12  ('nats.aio.client', 'ERROR', 'nats: encountered error')
     1  ('uvicorn.error', 'INFO', 'Application startup complete.')
     ...
```

≈86k records/day/replica, ~1.5 KB each ≈ 130 MB/day/replica of identical tracebacks, for as long as
the outage lasts. Pre-fix this was bounded by the pod being restarted; A-008 deliberately removes
that bound, so the log volume is now unbounded in duration — on the same node disk the new Envoy
access log is writing to. **Required:** pass an `error_cb` to `nats.connect()` that logs the first
failure and then at most one line per minute (or raises `reconnect_time_wait` with jitter), so an
outage is one WARNING per minute rather than a traceback per second.

**Minor, no change required:** `post_telemetry` gates only on `js is None`, so while nats-py is
*disconnected but reconnecting* a request takes the publish path and waits out `timeout=5` before
its 503. Correct, just slow; consulting `_nc.is_connected` would make it fast. Bounded by
`--limit-concurrency` and B-110.

## A-011 — CHANGES REQUESTED

**Landed and verified.** `request_timeout: 10s` and `request_headers_timeout: 5s` on the telemetry
HCM, `max_request_headers_kb: 16`, `per_connection_buffer_limit_bytes: 1048576` on the listener,
the Buffer filter at 1 MiB, and (B-110) circuit breakers on `ingest_api`. The config loads in the
real binary — my own run, throwaway certs, **`make-ca.sh` not run and `tools/certs/out/` not
read**:

```
loading 2 cluster(s) / loading 2 listener(s)
configuration '/cfg/envoy.yaml' OK
```

`request_timeout` demonstrably bites: a valid-cert client that sent headers claiming 80 MB and then
nothing got `HTTP/1.1 408 Request Timeout` at 10.0 s. That is the slowloris half of the finding,
working. The fixer's two default corrections are right — `max_request_headers_kb` really does
default to 60 KiB (so 16 is a tightening) and `per_connection_buffer_limit_bytes` really is 1 MiB
already (so stating it changes nothing today). My finding was wrong to call all of them
"unlimited"; accept both corrections. `test_the_router_is_the_last_http_filter` is a better test
than I asked for: a filter ordered after the router never runs, which is exactly how a body cap
stops capping.

### Required change A-011/1 — there is still no cap on concurrent downstream connections

The finding named the connection-count half explicitly ("a client with any valid cert can hold
connections open indefinitely … with no connection cap", Verify: "open 200 concurrent TLS sessions
and confirm Envoy stops accepting"). Nothing in the new config does that: no `overload_manager`, no
`envoy.filters.network.connection_limit`, no `max_requests_per_connection`. Envoy says so itself,
on startup, in my run:

```
[warning][main] [source/server/server.cc:948] There is no configured limit to the number of
allowed active downstream connections. Configure a limit in
`envoy.resource_monitors.global_downstream_max_connections` resource monitor.
```

This is not merely unfinished — adding the Buffer filter **moves the OOM target** rather than
removing it. The filter buffers up to 1 MiB per in-flight request before the router is reached, so
the cluster circuit breaker (which counts requests *to* the cluster) does not bound it. The Envoy
sidecar's limit is `192Mi` (`deploy/k8s/base/ingest.yaml:118-119`), so on the order of 150
concurrent 1 MiB uploads OOMKill the TLS terminator — which also serves the metrics listener.
Attacker cost went up roughly 150× (one 80 MB body → ~150 concurrent 1 MiB bodies) and the blast
radius moved from one app container to the pod's only ingress. That is progress, not completion,
and the fixer's "Not done" list mentions only `local_ratelimit`.

**Required:** either add the overload manager Envoy names —
`envoy.resource_monitors.global_downstream_max_connections` with a limit sized against 192Mi (128
is a defensible number: 128 MiB of worst-case buffering plus Envoy's own ~40 MB) — or a
`connection_limit` network filter on the telemetry listener; **or** record the omission in
REPORT.md §6 with the arithmetic, the way `local_ratelimit` was. What is not acceptable is leaving
Envoy's own startup warning unanswered and unmentioned while the config it warns about now buffers
a megabyte per request.

## A-012 — CHANGES REQUESTED

### The premise correction is confirmed — say it plainly

The fixer is right and my finding was wrong on the uvicorn half. Mechanism, from the pinned image:

```
uvicorn/config.py:392
  if self.access_log is False:
      logging.getLogger("uvicorn.access").handlers = []
      logging.getLogger("uvicorn.access").propagate = False

uvicorn/protocols/http/httptools_impl.py:58
  self.access_logger = logging.getLogger("uvicorn.access")
  self.access_log = self.access_logger.hasHandlers()
```

`configure_logging()` runs in `Config.__init__`, i.e. **before** the app is imported;
`fc_common.logging.setup()` then clears the handlers and sets `propagate = True`
(`libs/fc_common/fc_common/logging.py:55-58`); and uvicorn decides per connection via
`hasHandlers()`, which walks to the root logger our JSON handler is on. So `--no-access-log` is
silently undone. Observed, in the same real-CMD run:

```
{"ts":"...","level":"INFO","service":"ingest-api","logger":"uvicorn.access",
 "msg":"127.0.0.1:46456 - \"POST /v1/telemetry HTTP/1.1\" 413"}
```

**A-012's "a successful ingest produces no log line anywhere" is false.** What survives is
narrower and still true: that line carries no `vehicle_id`, no `batch_id`, and a peer address that
is always `127.0.0.1` (the sidecar), so it cannot answer "which vehicle sent what, when" and it
does not meet §9's "`vehicle_id` and `batch_id` on every line". A-012 should be rewritten as *the
one line that exists is unattributable*, not as *there is no line*. It also means
`--no-access-log` in the Dockerfile is decorative — worth a comment wherever the lead records this.

### The Envoy half is good, and I verified it behaviourally

Both logs fire for real. Failed handshake (anonymous client against
`require_client_certificate: true`), listener-level log:

```
{"msg":"downstream_connection","tls_failure":"TLS_error:|268435648:SSL_routines:OPENSSL_internal:
  PEER_DID_NOT_RETURN_A_CERTIFICATE:TLS_error_end","cert_subject":null,"cert_fp":null,
  "bytes_received":0,"duration_ms":2,"peer":"127.0.0.1","service":"envoy","level":"INFO"}
```

That is the half of the audit trail that did not exist at all, and it answers §8.1's negative
tests with something better than an exit code. Successful request (valid client cert, the 413
above), HCM log:

```
{"msg":"telemetry_request","status":413,"method":"POST","path":"/v1/telemetry",
 "cert_subject":"CN=sim-car-0,OU=vehicles,O=Throwaway",
 "cert_fp":"640bac7365e2c20c26d34ebe988a3c8b7d24f44e2ea6aa811c2cf05dbf04f6bb",
 "response_flags":"-","bytes_received":1171359,"duration_ms":2}
```

`cert_subject` comes from the verified peer certificate, which is what makes the line authoritative
rather than a record of the device's own claim. Field names mirror `fc_common/logging.py`, so one
grep spans both. `test_the_access_logs_carry_no_certificate_material` is a genuinely good addition —
it fails the build if `%DOWNSTREAM_PEER_CERT%` is ever added. Two cosmetic observations: the
"empty when the handshake failed" comment is slightly off (JSON `null`, not `""`), and the
listener log fires on **every** connection close, not only rejected ones, so a device with
keep-alive produces one connection line plus one line per request.

### Required change A-012/1 — the 202 path still has no attributable line

My Fix had two halves; only the Envoy half landed. With the premise corrected the remaining gap is
exact and small: **nothing anywhere emits `batch_id` on an accepted batch**, because Envoy cannot
see the body and uvicorn's access line carries neither id. §9 requires both on every line, and
`batch_id` is the only thing that lets one batch be followed across the seven hops — the stated
reason the JSON logger exists. **Required:** one INFO line on the accept path (`main.py:432-435`)
with `vehicle_id`, `batch_id`, reading count and published subject — or an explicit deferral in
REPORT.md §6 saying batch-level correlation on the 202 path is out of scope for P2. Four of the five
non-202 outcomes already log; the success path is the hole.

### Flagged — retention, not volume

At 50 vehicles the telemetry listener now writes ~12.5 request lines/s/pod plus connection lines,
~330 B each ≈ 360 MB/day/pod. I think that is the right trade for the only authentication point in
the system, and I am not asking for sampling. But kubelet's default container-log rotation (10 MiB
× 5) means the "authoritative device audit trail" retains roughly **3–4 hours**, and no shipper
exists (A-A04/B-207). Either record that bound in REPORT.md or note it as what the logging tier
must fix. The decision to leave the observability listener unlogged is correct and the test pinning
it is a nice touch.

## A-014 — APPROVE

`MAX_DTCS_PER_BATCH = 64` applied as `Field(default_factory=list, max_length=64)` at
`models.py:132`, with the comment carrying the processor-side cost (serial UPSERTs → `ack_wait` →
redelivery on top of itself). Both sides of the cap are probed: `test_too_many_dtcs_rejected` with
10,000 codes, and `test_the_dtc_cap_is_not_narrower_than_a_real_fault_cascade` asserting exactly 64
still parses — so a later tightening to, say, 8 fails the build, which is the right pair of tests.
Reaches ingest as a 400 and the sim drops it without retrying (A-002's analysis). No regression:
`readings` is still deliberately uncapped in the model and
`test_oversized_batch_is_not_a_model_error` still passes at 501.

---

## Not my rulings — objections only

**A-101 (A2's/F2's, in my file).** Declaring `TELEMETRY_DLQ` from ingest is the right home, the
`discard=OLD` / `deny_purge=False` inversion is correctly argued, and
`test_the_dlq_stream_is_declared` checks the non-overlap with `TELEMETRY.*` rather than just the
name. Three objections for A2/F2: (1) the subject is a *string constant duplicated across two
services* — ingest's `settings.dlq_subject` and whatever the processor publishes to can drift
silently, and a typo there means poison batches vanish exactly as they do today; it belongs in
`fc_common`. (2) `_refresh_stream_gauges()` covers only `settings.stream_name`, so the DLQ has no
`jetstream_stream_bytes` series — a 256 MiB ring buffer with `discard: old` and no gauge is a
silent dropper of the evidence it exists to preserve. (3) Nothing consumes or alerts on it, so "a
DLQ nobody can read on Monday morning" is still the state; the 7-day `max_age` is the only reason
that is survivable.

**B-110 (B2's, in my file).** I object to the numbers, not the mechanism: `max_connections: 64` and
`max_requests: 64` sit **above** uvicorn's `--limit-concurrency 32`, so the proxy is configured to
drive the app into its own blunt 503 before the circuit breaker trips — see A-003/1, where I state
the invariant. Separately, `max_pending_requests: 32` + `max_requests: 64` admits up to 96
outstanding requests toward a single-process uvicorn whose publish awaits 5 s, which is a 30 s tail
by construction against §9's p99 < 100 ms; 64 total would still be 16× steady state. The
`response_flags: UO` story is sound and I verified the field is populated and present in the access
log.

## The four public-behaviour changes (and the other four)

| # | Change | Verdict |
|---|---|---|
| 1 | `/readyz` no longer reflects NATS | **Acceptable as implemented.** The gauge + 503-rate replacement is right, the probe needs no edit, and the docstring explains it. Make sure the alert actually moves to `ingest_nats_connected == 0`, or the signal is lost rather than relocated. |
| 2 | 413 is now also a body-size code | **Acceptable.** >1 MiB could never be published anyway; the sim drops 413 without retrying; both the app and the proxy agree on 1 MiB. Document the code's second meaning in the API contract. |
| 3 | 503 reachable at startup | **Acceptable, and strictly better** than a pod that never binds. Verified. |
| 4 | `--limit-concurrency 32` → 503 above the limit, probes included | **Not acceptable as implemented** — see A-003/1. The residual the fixer flags is real and worse than stated: the gate counts *connections*, readiness fails at ~15 s before liveness at ~30 s, and the proxy's own cap is twice the app's. |
| 5 | Dotted `vehicle_id` now 400 | **Acceptable.** Nothing produces one; the 400 is dropped and counted. |
| 6 | >64 `dtcs` now 400 | **Acceptable.** |
| 7 | B-110's new 503 source at the proxy | **Acceptable in principle**, numbers objected to above. |
| 8 | One Envoy log line per request and per connection | **Acceptable**, with the ~3–4 hour retention bound recorded. |

**Is `--limit-concurrency 32` failing `/healthz` under a flood worth escalating? Yes.** Not for
the reason the report gives. Liveness at ~30 s is the lesser half; readiness fails first at ~15 s,
and a NotReady ingest pod empties the NodePort endpoint list so devices get a TCP reset instead of
a 503 — reintroducing, under flood, the exact symptom A-008 was fixed to remove. Combined with
B-110 allowing 64 connections against a 32-connection gate, the system is currently configured to
reach that state before any of its clean shedding paths engage. The fix is two numbers and a
comment, so escalate it into this wave rather than REPORT.md §6.

## Coverage of this re-review

Read in full: `findings-A1.md`, `F1.md`, `00-inventory.md` §3/§5, the complete diff of
`libs/fc_common/fc_common/models.py`, `services/ingest-api/{Dockerfile,app/main.py,app/settings.py}`,
`deploy/envoy/envoy.yaml`, `tests/unit/test_models.py`, and both new test files line by line; plus
`requirements-dev.txt`, the `ci.yml` diff, `tests/unit/conftest.py`,
`deploy/k8s/base/ingest.yaml` (probes/limits), `deploy/compose/docker-compose.yml` (ingest),
`vehicle-sim/app/main.py:193-227` (status handling) and `fc_common/logging.py`.

Ran: host `pytest` (300 passed / 5 skipped, and 60/60 on `test_models.py`); the three files against
pinned deps in `fleetcontroller-ingest:latest` (101 passed); the real uvicorn CMD with NATS
unreachable (startup, probes, 413-in-0.000 s, metrics, log-volume count); nats-py 2.9.0
introspection (`StreamConfig` fields, `DiscardPolicy`, ns conversion, `is_closed`,
`_send_publish`, `drain`); uvicorn 0.34 source introspection (`access_log` gating,
`limit_concurrency` gate, `on_body`); `envoy --mode validate`; and a live `envoyproxy/envoy:v1.32`
with the new config exercising an anonymous handshake, a valid-cert 1.5 MiB POST and a
headers-only POST, reading both access logs.

Could not assess: the `deny_purge` true→false update rejection (no broker; stated as analysis);
`global_downstream_max_connections` sizing against real Envoy RSS (estimated, not measured); and
anything needing a cluster. All Envoy runs used throwaway in-container certificates —
`tools/certs/out/` was never read and `tools/certs/make-ca.sh` was never run.

---
---

# Round 2 — re-review of F1's five fixes

All five land. **No finding remains CHANGES REQUESTED**; every verdict in the round-1 table is now
APPROVE. Verified behaviourally rather than by reading the report, in the pinned images.

| Round-1 item | Round-2 verdict |
|---|---|
| **A-003/1** caps inverted against `--limit-concurrency` | **APPROVE — closed** |
| **A-008/1** drain guard untested | **APPROVE — closed** |
| **A-008/2** one traceback/second during an outage | **APPROVE — closed** |
| **A-011/1** no downstream connection cap | **APPROVE** — derivation critique below, no change required |
| **A-012/1** 202 path unattributable | **APPROVE — closed** |
| `fc_common/logging.py` (shared library) | **No regression to fleet-api.** One latent idempotency trap, note below |
| **A-013** closed by the new `verified` field? | **No — downgrade MEDIUM → LOW.** One of four items landed |
| 4 `asyncio` "Future exception was never retrieved" | **No finding of its own.** REPORT.md §6 line |

Suites: host `pytest tests/ -q -ra` → **386 passed, 5 skipped** (300 at round 1, 62 at baseline);
the four files in my slice against pinned deps in `fleetcontroller-ingest:latest` → **114 passed**
(101 at round 1: +4 logging, +6 contract, +3 Envoy). Guardrails unchanged and kept:
`make-ca.sh` not run, `tools/certs/out/` not read, read-only git, nothing installed on the host.

## Priority 1 — `fc_common/logging.py` does not regress fleet-api

This was the only round-2 edit able to break another team's approved work, so I drove uvicorn's
**real** config path in the fleet-api image rather than reasoning about it. Both arms, plus a
repeat call:

```
LOGGING_CONFIG[uvicorn.access] = {'handlers': ['access'], 'level': 'INFO', 'propagate': False}
--- ARM A: fleet-api (no --no-access-log) ---
  after Config()      access(handlers=1, propagate=False, hasHandlers=True)   error(hasHandlers=True)
  after setup()       access(handlers=0, propagate=True,  hasHandlers=True)   error(hasHandlers=True)
  after 2nd setup()   access(handlers=0, propagate=False, hasHandlers=False)  error(hasHandlers=True)
--- ARM B: ingest-api (--no-access-log) ---
  after Config()      access(handlers=0, propagate=False, hasHandlers=False)  error(hasHandlers=True)
  after setup()       access(handlers=0, propagate=False, hasHandlers=False)  error(hasHandlers=True)
```

**Arm A is what F3's A-207 needs and it is intact:** uvicorn's default `dictConfig` attaches exactly
one handler to `uvicorn.access`, the new branch therefore does not fire, the handler is rehomed onto
the JSON formatter and `hasHandlers()` stays True — so fleet-api keeps logging one JSON access line
per request, including the 401s and 503s no route body produces. `fleet-api/app/main.py:37` calls
`setup("fleet-api")` once at import and its CMD carries no `--no-access-log`
(`services/fleet-api/Dockerfile:39`), so arm A is the only arm it can take. Arm B is correct too,
and the handler list is a sound discriminator: uvicorn's disabled state is the *only* one that
leaves the list empty (`uvicorn/config.py:392`). `uvicorn.error` is unconditionally rehomed in both
arms, so startup/shutdown lines are never suppressed. The processor and the sim have no uvicorn
loggers at all, so the branch sets `propagate = False` on a logger nothing uses — harmless.

**And it works behaviourally.** Same 17-second ingest boot as below, three probe requests plus a
`/metrics` scrape: **zero `uvicorn.access` records**. At round 1 the identical run produced one per
request. The flag is real now.

### Note (not a required change) — `setup()` is no longer idempotent

Row 3 of arm A is the trap: a **second** `setup()` call in the same process sees the empty handler
list it left behind, concludes "deliberately off", and silently kills the access log
(`hasHandlers=False`). It cannot fire in production — every service imports its `app.main` once, no
Dockerfile uses `--reload`, and `--workers` would fork fresh processes — and the test suite is
immune because `test_logging.py` sets the handler list explicitly under an autouse restore fixture.
But it is a loaded gun in a shared library, and the fix is one clause: the disabled signature is
`handlers == [] and propagate is False`, while the already-rehomed signature is
`handlers == [] and propagate is True`, so

```python
if name == "uvicorn.access" and not lg.handlers and not lg.propagate:
```

distinguishes them and makes repeat calls idempotent. Verified against the table above: arm A's
first call never reaches the branch (one handler), arm B's does (no handlers, propagate False).
Worth taking whenever the file is next open; not worth a round 3.

## Priority 2 — the `max_active_downstream_connections: 64` derivation

**Checked and accepted, with one inconsistency named.** My ~40 MB idle estimate was indeed ~25%
low; 49792–51456 kB flat across `--concurrency` 1/2/4 is the right measurement and the right
control (worker count is not the driver). I confirmed the monitor is live rather than merely
well-formed — real binary, throwaway certs:

```
configuration '/cfg/envoy.yaml' OK          # 2 clusters, 2 listeners
### startup warnings (round 1 had the global_downstream one) ###
0                                           # grep -c "no configured limit"
```

Envoy's own warning is **gone**, which is Envoy confirming a limit is configured — the cleanest
available evidence. My independent behavioural check got as far as "80 of 80 TCP connects accepted"
(the kernel backlog accepts; Envoy closes the excess); separating the 64 survivors needs `curl`,
`nc` or `python3`, none of which are in the Envoy image, so for that half I rely on F1's live
measurement plus the warning's disappearance.

**The 57 floor is correct and is the important half.** `max_requests` (24) + `max_pending_requests`
(32) = 56 downstream connections can be carrying admitted-or-queued requests, so a cap at or below
56 makes the connection monitor the first valve — and that valve sheds by accepting and immediately
closing the socket, i.e. a connection reset with no TLS and no HTTP status, which is the inverted
ordering defect of A-003/1 one layer out. ≥57 is right, and
`test_the_connection_cap_still_lets_the_breaker_shed_first` pins the relation rather than the
number, which is the correct way to encode it.

**The headroom is spent twice.** The ceiling of 94 is computed at 1 MiB/connection
(`(192 − 50 − 48) / 1`), while the survival check is computed at 2 MiB/connection
(`64 × 2 + 50 = 178 MiB = 93%`). Those are different memory models, and under the pessimistic one
the same 25% headroom yields a ceiling of `(192 − 50 − 48) / 2 = 47` — **below the 57 floor**, i.e.
the feasible window is empty and 64 "survives" only because the check is allowed to consume the
entire 48 MiB of headroom (93% leaves 14 MiB, not 48). Pick one model. My reading is that
2 MiB/connection double-counts the same megabyte: the Buffer filter accumulates into the stream's
decoder buffer, whose high watermark *is* `per_connection_buffer_limit_bytes`, so exceeding it stops
the downstream read rather than filling a second independent 1 MiB. Realistic worst case is
~1.1 MiB (body plus socket and TLS record buffers), giving `64 × 1.1 + 50 ≈ 120 MiB = 63%`. **64 is
safe, and 25% headroom is the right convention for a hard limit** — tcmalloc releases lazily, so RSS
is a high-water mark and slack is not optional. The write-up should just stop claiming both.

**What actually sets the floor in practice is legitimate keep-alive, not abuse** (note, no change
required). The telemetry HCM sets no `common_http_protocol_options.idle_timeout`, so Envoy's default
downstream connection idle timeout is 1 hour; a device posting every 2 s holds its connection
indefinitely. At 50 vehicles that is ~25 permanently-open connections per sidecar across two
replicas — but if one replica is NotReady, all 50 land on one Envoy and the cap has ~14 slots of
margin, before any burst. F1's comment at `envoy.yaml:53-56` ("past roughly 60 vehicles this number
and the 192Mi limit have to move together") names exactly this boundary, which is why it is a note
and not a finding. The one-line decoupling, for whoever touches the HCM next:
`common_http_protocol_options: { idle_timeout: 60s }` — then the cap is sized by concurrency rather
than by fleet size.

## A-003/1 — closed

`max_connections: 24`, `max_requests: 24`, `24 < 32 - 2`. The invariant block at
`envoy.yaml:296-322` records the mechanism (`len(self.connections) >= limit`), the probe-budget
consequence, the ~15 s readiness path to a TCP reset, and why raising `INGEST_LIMIT_CONCURRENCY` is
the wrong lever — all of which is what I asked for and more than I asked for. Keeping
`max_pending_requests` at B2's 32 is right: a pending request occupies no upstream connection, so it
costs nothing against uvicorn's budget, and the queue depth is B2's trade to make.

The enforcement is the part I want to single out. `test_the_envoy_cap_stays_below_uvicorns`
(`test_envoy_config.py:244-254`) parses `INGEST_LIMIT_CONCURRENCY:-(\d+)` out of
`services/ingest-api/Dockerfile` and asserts `max_connections < limit - 2` for both knobs. Two
numbers in two files owned by two teams, coupled by a test that fails if either moves — that is the
right shape for this class of defect, and it is the thing that would have caught the original
inversion.

## A-008/1 and /2 — closed

`test_shutdown_does_not_drain_a_connection_that_is_not_connected` asserts `drained == 0` **and**
`closed == 1` on a client with `is_connected False`, which is precisely the state the pre-fix code
would have called `drain()` on; the companion test covers connected-at-the-check-but-broken-at-the-
drain. Proving them by reverting the guard in a throwaway copy is the correct way to show a
regression test regresses. The docstring also carries the detail I supplied from the nats-py source
(drain rejects a *reconnecting* client too, not only a closed one), so the reason the bug was
reachable is now written down next to the test.

The limiter is sound and I re-measured it. Same 17-second outage, same image, real CMD:

```
metric: ingest_nats_errors_total 17.0
metric: ingest_nats_connected 0.0
--- 16s outage, round 2 ---
     1  ('ingest-api', 'WARNING', 'nats error', 'suppressed=0')
     1  ('uvicorn.error', 'INFO', 'Application startup complete.', '')
     ... (no other records at all)
```

**17 errors counted, one line emitted** — against 12 full tracebacks in 12 s at round 1. The
`suppressed: N` field plus `ingest_nats_errors_total` means suppression is lossless, re-arming on
successful connect means the *next* outage still gets its traceback (`global _nc, _js,
_nats_problem_logged_at` at `main.py:239` is correctly declared, so the re-arm at `:261` actually
writes the module global — easy to get wrong), and routing the maintainer's own warning through the
same limiter is the right call since both fire together during an outage.
`test_the_nats_client_is_given_our_error_callback` asserts `error_cb is _on_nats_error` at the
`nats.connect` boundary, without which the whole limiter would be dead code — exactly the test that
needed to exist.

## A-012/1 — closed

`main.py:527-541` logs `batch accepted` with `vehicle_id`, `batch_id`, `readings`, `bytes`,
`subject` and `verified`, and `test_an_accepted_batch_is_logged_with_its_ids` asserts all of them.
With `--no-access-log` now real (priority 1), the accept path is attributable for the first time and
`batch_id` exists at the pipeline's first hop, which is what §9 asked for and what makes the
seven-hop grep possible. Combined with the Envoy HCM line (`cert_subject` from the verified peer
certificate) and the listener line (`tls_failure`), the write boundary now has: who connected,
whether their handshake succeeded, what they sent, what they got, and which batch it was. A-012 is
fully resolved, premise correction included.

## Priority 3 — A-013 is **not** closed: downgrade MEDIUM → LOW

The `verified` field is the item I called the minimum, and it closes the part that mattered: an
unverified 202 is no longer byte-for-byte indistinguishable from an mTLS-verified one, and it is now
distinguishable **per batch** rather than per process, which is stronger than what I asked for. Two
of the four fix items remain, and one of them answers a question the log field structurally cannot:

1. **No startup warning when `allow_insecure_identity` is true.** Grepped: the flag appears only at
   `settings.py:30` (default `False`) and `main.py:385` (the branch). The per-batch field tells you
   an acceptance *was* unverified — it cannot tell you the flag is **armed**, because if every device
   happens to present a valid certificate the insecure branch is never taken and every line reads
   `verified: true`. "Is the dangerous flag on in this environment?" still has no answer from a
   running system. One `log.warning` at import.
2. **No `test_settings.py::test_insecure_identity_defaults_false`.** Grepped `tests/unit/` for
   `allow_insecure|insecure_identity`: no match anywhere. The fleet-api analogue exists
   (`test_fleet_scope.py:36`), so this service is still the one without the guard on its most
   security-relevant default.

Also unchanged: `identity.cert_fp` is still assigned and never read (B-203's angle).

**Ruling:** A-013 moves from MEDIUM to **LOW** with those two one-line items recorded in REPORT.md
§6. It should not consume round 3 — the observability gap that justified MEDIUM is gone.

## Priority 4 — the 4 `asyncio` tracebacks do not warrant a finding

**I could not reproduce them.** My 17-second outage run above, counting every record including the
shutdown sequence, produced **zero** `asyncio` records of any kind — so whatever the trigger is, it
is narrower than "one outage". What I can say from the shape F1 reports is enough to rule:

- **Identical in both arms** ⇒ not caused by the limiter, and pre-existing, so it is not a round-2
  regression and not something this wave introduced.
- **Fixed at 4 per outage *start*, not per retry** ⇒ bounded, so it is noise rather than the leak
  signature. If it scaled with outage duration (as the 1/s traceback did) it would be a real
  finding, because never-retrieved futures that accumulate are leaked tasks. The round-1 measurement
  rules that out: 12 s produced 12 `nats.aio.client` records and nothing else.
- **The only local remedy is a custom `loop.set_exception_handler`,** which would also swallow
  never-retrieved-future bugs in *our* code — a strictly bad trade for four lines per outage. The
  honest fix is upstream in nats-py's connect-retry task handling.

**Ruling:** no finding. One line in REPORT.md §6 under known log noise, naming it as upstream and
bounded, so the next person who sees it in a demo does not chase it.

## `deny_purge` — accepted as resolved

Documentation was what I asked for and `main.py:165-182` delivers both consequences: the purge
hammer is gone for good once any environment runs it, and a revert to `False` makes `_declare()`'s
`update_stream` fallback fail with ingest 503ing permanently on one WARNING. Marked UNVERIFIED in
the code, which is accurate — nobody in this review has had a live `nats-server`, and standing one
up needed either a new docker network or host networking, both avoided under guardrail 4. Carried in
REPORT.md §6 is the right disposition.

## Round-2 coverage

Read: the current state of `libs/fc_common/fc_common/logging.py`, `services/ingest-api/app/main.py`
(lines 60-205, 225-360, 505-565), `services/ingest-api/Dockerfile`, `deploy/envoy/envoy.yaml`
(overload manager, cluster block, invariant comment), `tests/unit/test_logging.py` in full, and the
round-2 additions to `test_ingest_contract.py:528-650` and `test_envoy_config.py:230-300`; plus
`services/fleet-api/Dockerfile`, `fleet-api/app/main.py:35-37` and all four services' `setup()`
call sites for the shared-library check.

Ran: host suite (386/5); the four files in the ingest image against pinned deps (114);
`uvicorn.config.Config` both arms plus a repeat call in the **fleet-api** image; a 17-second
real-CMD ingest outage measuring log records against `ingest_nats_errors_total` and confirming no
`uvicorn.access` lines; `envoy --mode validate` and a live `envoyproxy/envoy:v1.32` boot confirming
the startup warning is gone; and an 80-connection TCP offer against the live listener.

Not reproduced / not assessed: the 4 `asyncio` tracebacks (zero in my window — ruled on shape);
the 64-of-80 survivor count (no `curl`/`nc`/`python3` in the Envoy image); the `deny_purge`
true→false rejection (no broker). Throwaway in-container certificates throughout.
