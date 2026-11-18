# findings-A1 — ingest-api, fc_common, Envoy

Reviewer A1. Slice: `services/ingest-api/**`, `libs/fc_common/**`, `deploy/envoy/envoy.yaml`.
`nats` not importable in the review env, so the two injection findings are stated on
input-validation grounds (which hold regardless) with the source locations to read.

## HIGH

### A-001 — `batch_id` has no charset constraint and is interpolated into a NATS header
`libs/fc_common/fc_common/models.py:70` (reached at `services/ingest-api/app/main.py:161`)

`Field(min_length=8, max_length=64)` constrains length only, and the value becomes
`headers={"Nats-Msg-Id": batch.batch_id}`. A `batch_id` containing `\r\n` (legal in JSON via
escapes, legal under the model) injects arbitrary additional JetStream publish headers into the
`HPUB` header block, which is a CRLF-delimited `Key: Value` list. nats-py's serializer applies
`value.strip()`, which removes leading/trailing CRLF but not embedded CRLF.

Reachable headers include `Nats-Expected-Last-Sequence` / `Nats-Expected-Last-Msg-Id` (forces
publish rejection → a self-inflicted permanent 503 loop, since the sim retries 503 forever with
the same payload — the poison-pill livelock §6.5 exists to avoid) and `Nats-Rollup: all`, which
purges the entire TELEMETRY stream. The only thing preventing stream destruction today is the NATS
server default `allow_rollup_hdrs=false`, which **this code never asserts** — `StreamConfig` at
`main.py:56-66` simply omits the field. One `allow_rollup` added for a legitimate reason turns this
from HIGH into "any one device wipes the fleet's buffer". Fully attacker-controlled under Compose;
under mTLS it still only requires a CA-issued cert, as `batch_id` is never cross-checked.

**Fix:** `batch_id: str = Field(min_length=8, max_length=64, pattern=r"^[A-Za-z0-9_-]+$")` —
accepts both the plan's ULID (§5.1) and the sim's actual `uuid.uuid4().hex`. Belt-and-braces: set
`allow_rollup_hdrs=False` and `deny_purge=True` explicitly in `StreamConfig`.

**Verify:** `TelemetryBatch.model_validate({..., "batch_id": "AAAAAAAA\r\nNats-Rollup: all", ...})`
must raise; today it parses. Confirm the mechanism by reading `Client._send_publish` in nats-py
2.9.0 (`hdr.extend(value.encode())` after `value.strip()`).

### A-002 — `vehicle_id` has no charset constraint and is interpolated into the NATS *subject*
`libs/fc_common/fc_common/models.py:71` (reached at `main.py:159`)

Subject is `f"{settings.subject_prefix}.{batch.vehicle_id}"` and nats-py validates only
non-emptiness. The `PUB`/`HPUB` protocol line is space-delimited, so a `vehicle_id` containing a
space shifts the argument list and the trailing token is parsed as the reply-to subject — the
message lands on a *different* subject (`TELEMETRY.a` for `"a b"`), which still matches the
stream's `TELEMETRY.*` filter and is therefore **stored under another vehicle's subject**. CRLF
injects a complete NATS protocol command.

Distinct from the documented accepted risk: §16 accepts that Compose trusts the body's
`vehicle_id` *as an identity claim* — vehicle impersonation, a bounded consequence. It does not
accept protocol injection into the broker. Under mTLS it requires a cert whose CN contains a space
— X.509 CNs routinely do — so it reduces to CA hygiene, which A-015 says is unverified.

**Fix:** `vehicle_id: str = Field(min_length=1, max_length=64,
pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]*$")` in the shared model so sim, ingest and processor all
agree. Tighten to `^sim-car-(0|[1-9][0-9]*)$` once §10's `pod name == CN == vehicle_id` invariant is
the only producer.

**Verify:** `TelemetryBatch.model_validate(batch(vehicle_id="a b"))` must raise; then
`nats stream view TELEMETRY` after posting that body and check the stored subject.

### A-003 — the whole request body is read into memory before any auth, validation or size check
`services/ingest-api/app/main.py:107`

`raw = await request.body()` with no size limit. No `Content-Length` check, no
`--limit-max-request-size`/`--limit-concurrency` on uvicorn (`Dockerfile:19`), no
`envoy.filters.http.buffer` or `max_request_bytes`, no `request_timeout`. The 500-reading cap at
:121 runs *after* `json.loads` has materialised the document, so it provides zero memory
protection — and is trivially sidestepped (`{"readings":[1 valid], "junk":"<80 MB string>"}` passes
the 413 check and fails later at `extra="forbid"`).

The container limit is 256Mi. A single ~80 MB body, or two or three concurrent, OOMKills the pod;
in a loop it holds both replicas (HPA max 4) in a restart loop — a total ingestion outage caused by
one device. Peak is worse than the body size: Starlette accumulates chunks in a list and joins
them, so the bytes exist twice, then again as Python objects. NATS' own `max_payload` default is
1 MiB, so **any body over ~1 MiB is guaranteed to fail at publish anyway** — accepting and parsing
it is pure waste. A legitimate 500-reading batch is ~36 KB, so a 1 MiB cap has 25× headroom.

**Fix:** reject on `Content-Length` before awaiting the body and cap the accumulated size when it
is absent (chunked), returning 413; add `request_timeout: 10s` and `request_headers_timeout: 5s` to
the telemetry HCM plus a Buffer filter at `max_request_bytes: 1048576`; add `--limit-concurrency` so
a NATS slowdown cannot pile up unbounded in-flight bodies each holding its own copy.

**Verify:** POST an 80 MB body and watch `kubectl get pod -l app.kubernetes.io/name=ingest` report
`OOMKilled`. After the fix it must return 413 without the body being read.

### A-004 — `ts` is unbounded, so one wrong device clock permanently damages the hypertable
`libs/fc_common/fc_common/models.py:28`

The only validator (`_tz_aware`, :32-37) attaches UTC to naive timestamps; nothing rejects 1970 or
2099. There is no `CHECK` on `readings.ts` either.

`ts` is the hypertable partition key with `chunk_time_interval => '1 day'`. A device with a wrong
clock — the most common real-world embedded defect — creates one chunk *per distinct day it
reports*, each with two indexes; a device cycling a century creates ~36,500 chunks and destroys
planning time. Far-future rows are never compressed and never dropped (both policies are age-based)
so they are permanent, uncompressible residents of the 20Gi PVC. They also fall outside the
continuous aggregate's `start_offset => '3 hours'` window, so `res=1m` silently omits them; and
because `(vehicle_id, metric, ts)` is the idempotency key, a device re-sending a sample with a
drifted `ts` **defeats `readings_pk` and writes duplicate rows** — breaking the "effectively-once
storage" invariant from the producer side rather than the consumer side.

**Fix:** bound it in the shared model so sim, ingest and processor agree:
```python
@field_validator("ts")
@classmethod
def _bounded(cls, v: datetime) -> datetime:
    v = v.replace(tzinfo=timezone.utc) if v.tzinfo is None else v
    now = datetime.now(timezone.utc)
    if not (now - timedelta(days=7) <= v <= now + timedelta(minutes=5)):
        raise ValueError(f"ts {v.isoformat()} outside the acceptable window")
    return v
```
Past bound matches the 7-day retention policy; future bound is clock skew only. Both are generous
against the sim's 30-minute buffer horizon. **(Merges with A2's A-114, which reached the same
conclusion from the rollup side — A1 owns the model fix.)**

**Verify:** a 2099 reading must raise; then post it on a running stack and watch
`SELECT count(*) FROM timescaledb_information.chunks WHERE hypertable_name='readings'` increment.

### A-005 — the dedup mechanism is inert: the sim mints a fresh `batch_id` on every retry
`main.py:161` (producer side `services/vehicle-sim/app/main.py:64` — A4's file)

The header is set correctly and `duplicate_window` is 120 s. But the sim rebuilds the body with a
**new** `uuid.uuid4().hex` on each attempt: `flush()` pops a chunk, builds `body` with a fresh UUID,
and on 503 pushes the chunk back (sim `main.py:87-93`), so the next attempt gets a different
`Nats-Msg-Id`.

Plan §6.2 names `duplicate_window` + `Nats-Msg-Id` as one of three mechanisms giving
"effectively-once end to end", specifically to absorb "sim retries after a 503". That mechanism is
**inert**: nothing in this system ever re-sends the same `batch_id`, so the §8.1 matrix row
"Duplicate `batch_id` within 2 min → 202, no duplicate rows" passes only because the condition never
arises, and §14's "`Nats-Msg-Id` deduplication verified" can only have been a hand-crafted test.
The case it covers is real and dangerous: `timeout=5` at :163 means a *lost PubAck* — message
stored, ack delayed — returns 503, and the device resends the same readings as a second stream
message. Today only `readings_pk` saves the row count; the stream carries the duplicate bytes, two
counters over-count, and the extra bytes accelerate the `max_bytes` exhaustion in A-006/P-2 where
loss falls on *other* vehicles. Note the 2-minute window is far shorter than the sim's 30-minute
buffer horizon, so even fixed, dedup covers only fast retries.

**Fix:** in the sim, mint the `batch_id` once per chunk and keep it across retries (hoist line 64
above the retry loop, or carry `(batch_id, chunk)` tuples on the buffer). Optionally derive it
deterministically from the chunk contents so it survives a restart. **Owner: A4.** Ingest needs no
change.

**Verify:** a sim-side test driving `flush()` through a 503 then a 202, asserting both requests
carried the **same** `batch_id` — fails today.

### A-006 — `DiscardPolicy.OLD` resolves backpressure by deleting unacked data, unobserved
`services/ingest-api/app/main.py:65`

Publisher side of the mechanism A2 filed as A-101 and B2 as B-103; full cost/benefit in the P-2
verdict below. When the stream hits `max_bytes` (4 GiB) or `max_age` (24 h), NATS removes the oldest
messages regardless of whether the durable consumer acked them, the publish still returns a normal
PubAck, ingest returns 202, and the device deletes its buffered copy. The one signal that exists,
`processor_consumer_pending`, **falls** while data is being destroyed — indistinguishable from a
healthy drain, and it makes KEDA scale the processor *down* mid-loss.

**Fix:** `discard=DiscardPolicy.NEW`; the 503 + `Retry-After` path at :164-176 already handles the
resulting publish error and is already the documented behaviour (§6.1 step 7). Add the
`ingest_batch_bytes` histogram §9 specifies and is missing, plus `jetstream_stream_bytes` /
`jetstream_stream_messages` gauges polled from `_js.stream_info()`.

**Verify:** `nats stream info TELEMETRY` shows `Discard Policy: Old` today. After the change, scale
the processor to 0, drive load until `bytes` approaches `max_bytes`, and confirm ingest returns 503
with `Retry-After: 5` while `first_seq` stays at 1 — today `first_seq` advances silently.

## MEDIUM

### A-007 — two reachable `json.loads` failures return 500, not the contracted 400
`main.py:109-112`

`except json.JSONDecodeError` misses both. **Verified locally:** invalid UTF-8 bytes
(`b'{"batch_id": "\xff\xff\xff\xff\xff\xff\xff\xff"}'`) raises `UnicodeDecodeError` — a `ValueError`
subclass but *not* a `JSONDecodeError` — and a ~40 KB deeply nested body
(`b'{"readings":' + b'['*20000`) raises `RecursionError`. Both escape the handler as an unhandled
500. Worse, a 500 never reaches `_reject`, so `ingest_requests_total` does not increment at all, and
the sim treats `>= 500` as **retryable** — so a device with a corrupted buffer retries a
permanently-500 batch forever: the poison-pill livelock, arrived at through the 500 door.
**Fix:** `except (json.JSONDecodeError, UnicodeDecodeError, RecursionError)` → 400, plus a catch-all
`@app.exception_handler(Exception)` that increments `REQUESTS.labels(status="500")`.
**Verify:** post that body — 500 today, 400 after.

### A-008 — the 503 contract is correct in the app and unreachable in Kubernetes
`main.py:77, 189-194`

(a) `lifespan` awaits `_connect_jetstream()` before uvicorn binds, and with
`max_reconnect_attempts=-1` nats-py never retires a server, so the initial connect retries
indefinitely rather than raising — the HTTP server never starts and `/healthz`, which "deliberately
does not touch NATS", never answers at all. The liveness probe then CrashLoopBackOffs a pod whose
only problem is a dependency. Compose hides this behind `depends_on: service_healthy`; Kubernetes
has no such ordering. (b) `/readyz` returns 503 when NATS is disconnected, which removes the pod
from Service endpoints — and ingest is a **NodePort**, so with both replicas NotReady the NodePort
has zero endpoints and kube-proxy **rejects the connection**: the device gets a TCP reset, not 503 +
`Retry-After`. §14 verified the 503 behaviour under Compose, the one environment where readiness
does not gate traffic, and it silently changed when the images moved to kind. No data is lost (the
sim buffers) but the server-side 503 counter never increments, the device falls back to its own
backoff instead of the server's hint, and the HPA cannot scale on all-NotReady pods.
**Fix:** move the connect into a background task so the app serves immediately and answers 503 until
connected (which also makes `/healthz`'s docstring true), or at minimum add a `startupProbe`;
and decouple readiness from NATS, exposing an `ingest_nats_connected` gauge for alerting instead.
**⚠ Public-behaviour change (readiness semantics) — flagged per guardrail 6.**
**Verify:** on kind, scale nats to 0 and POST from a sim pod — connection refused today, expect 503.

### A-009 — `except Exception: update_stream(config)` masks real errors and resets unowned fields
`main.py:67-72`

A bare `except` treats every `add_stream` failure as "already exists", so a genuine error
(JetStream disabled, auth failure, invalid config) is masked and re-reported from `update_stream`.
And `update_stream` submits the **whole** config, so every field absent from this local
`StreamConfig` is reset to default on every ingest start: `max_msgs`, `max_msgs_per_subject`,
`max_consumers`, `allow_rollup_hdrs`, `deny_delete`, `deny_purge`, `num_replicas`, `placement`,
`republish`, `sources`. Any operational change made with the `nats` CLI is silently reverted by the
next pod restart — concretely, an operator who raises `max_bytes` to stop the A-006 data loss has it
revert to 4 GiB on the next rollout, with no event anywhere. With `replicas: 2` both pods race to
declare the stream on every rollout, so the window is not rare.
**Fix:** narrow to `nats.js.errors.BadRequestError` (check `err_code == 10058`); then `stream_info()`
and only update when a field this service owns actually differs, logging the diff at WARNING.
Declare the posture fields explicitly (`allow_rollup_hdrs=False`, `deny_purge=True`, `max_msg_size`).
**Verify:** `nats stream edit TELEMETRY --max-bytes=8GB`, restart ingest, `nats stream info` — back
to 4 GiB today.

### A-010 — Envoy's certificate and trust bundle are read once; nothing ever rolls the pods
`deploy/envoy/envoy.yaml:96-101`

All three TLS sources are `filename`. The comment at :89-95 correctly says Envoy reads them once and
"its renewal needs a rollout" — and **nothing in the repository performs that rollout**. The
`ingest-server` Certificate is `duration: 2160h` / `renewBefore: 720h`, so cert-manager rewrites the
Secret at day 60, kubelet updates the projected volume in place, cert-manager does not restart pods,
and there is no `reloader` annotation, rollout CronJob or Certificate-triggered hook anywhere. At
day 60 nothing happens; at day 90 Envoy serves an expired certificate while a valid one sits on disk
beside it. Every device handshake fails — a **total** ingestion outage with no log line (A-012) and
no alert. The same staleness applies to `trusted_ca`, so a CA rotation would keep trusting the old
root *and* reject every newly-issued device cert. A 90-day fuse is longer than a semester, which is
why testing will not find it. **(B3 reached the same conclusion as B-202 from the probe angle.)**
**Fix:** convert both to SDS with a `watched_directory`, which hot-reloads cert and trust bundle with
no new component and no rollout. Cheaper interim: a `reloader.stakater.com/auto: "true"` annotation.
**Verify:** `--mode validate` still passes (this is exactly the class the validator cannot catch);
behaviourally, compare `openssl x509 -enddate` on the mounted file against what
`openssl s_client -connect <node>:30443` presents, after forcing a renewal.

### A-011 — the internet-facing listener has no timeouts, no body cap, no rate limit, no circuit breakers
`deploy/envoy/envoy.yaml:26-33`

No `request_timeout`, `request_headers_timeout`, `per_connection_buffer_limit_bytes`,
`max_requests_per_connection`, connection-limit or `local_ratelimit` filter, no `circuit_breakers`
on `ingest_api`, no `overload_manager`. Envoy's defaults for all of these are "unlimited" except
`stream_idle_timeout` (5 min). Three compounding consequences: a client with any valid cert can hold
connections open indefinitely dribbling headers or body against a 2-replica deployment with no
connection cap — classic slowloris against the only write path; there is no per-device rate limit, so
one device can publish at line rate, and combined with A-006's `discard: old` that converts one
misbehaving device into **fleet-wide** loss of other vehicles' unprocessed data — a far shorter path
to P-2's outcome than a day-long processor stall; and the absence of a body cap here is half of A-003.
**Fix:** on the HCM `request_timeout: 10s`, `request_headers_timeout: 5s`, `max_request_headers_kb:
16`; on the listener `per_connection_buffer_limit_bytes: 1048576`; add
`envoy.filters.http.buffer` at 1 MiB and `envoy.filters.http.local_ratelimit` sized from the load
model (2 req/s steady, burst 30 to cover store-and-forward drain); `circuit_breakers.thresholds.
max_pending_requests` on `ingest_api`. **(B2 filed the circuit-breaker half as B-110.)**
**Verify:** open 200 concurrent TLS sessions and confirm Envoy stops accepting; watch
`envoy_listener_downstream_cx_active` on the 9100 scrape target.

### A-012 — a successful ingest produces no log line anywhere, and a failed handshake produces nothing
`services/ingest-api/Dockerfile:19` and `deploy/envoy/envoy.yaml` (`grep -c access_log` → 0)

uvicorn runs `--no-access-log` and neither Envoy listener configures an access log. `main.py` logs
only on the 403 mismatch (:134), the 400 (:146) and the 503 (:167). This is the system's write
boundary and its only authentication point — there is no answer to "which vehicle sent what, when,
and did anyone fail a handshake". The §8.1 negative tests ("assert the *handshake* fails") have no
evidence to assert against beyond an exit code, and §9's "structured JSON, `vehicle_id` and
`batch_id` on every line" is unmet for the 202 path. The gap is total rather than partial because no
Prometheus exists either (A-A04, B3's B-207), so the Envoy `ssl.*` counters that would partly
substitute are not collected.
**Fix:** add an `access_log` with `StdoutAccessLog` and a JSON format including
`%DOWNSTREAM_PEER_SUBJECT%`, `%DOWNSTREAM_PEER_FINGERPRINT_256%`, `%RESPONSE_CODE%`,
`%RESPONSE_FLAGS%`, `%BYTES_RECEIVED%`, `%DURATION%` — the peer-subject field makes the Envoy log the
authoritative device audit trail. Also set `access_log` at the *listener* level so rejected
connections are recorded. Keep `--no-access-log` on uvicorn but add one INFO line at :178.
**Verify:** `kubectl logs -c envoy deploy/ingest` during a run — silent today apart from startup;
then attempt a handshake with a foreign-CA cert and confirm a line naming the failure.

### A-013 — the insecure-identity path is bounded in code and invisible in operation
`main.py:96-98` and `app/identity.py:21-26`

`allow_insecure_identity` defaults `False`, the insecure branch is confined to one function, and the
result is marked `verified=False` — the code boundary is right. But `Identity.verified` and
`Identity.cert_fp` are **never read anywhere in production code** (only the assignments themselves),
so an unverified 202 is byte-for-byte indistinguishable from an mTLS-verified one: no log field, no
metric label, no header on the published message, nothing in the stream or the database. There is
also no startup warning when the flag is on. The plan's answer to "is the insecure path bounded?" is
"it is one line and P2 removes it" — true in code, false in operation: there is no way to confirm
from a running system whether the flag is set, or that Compose data was mixed into the same stream.
For the most security-relevant flag in the service, "bounded" should mean observable.
**Fix:** a startup `log.warning` when enabled; `verified` as a label on `REQUESTS` or a separate
`ingest_unverified_identity_total`; log `verified` on the accept path; add
`test_settings.py::test_insecure_identity_defaults_false` (a one-line guard that does not exist for
this service, though `test_fleet_scope.py:36` covers the fleet-api analogue). `cert_fp` stops being
dead when the denylist lands.
**Verify:** `grep -rn "\.verified" services/` returns only assignments today.

### A-014 — `dtcs` has no length cap, so one batch can hold ~14,000 codes
`libs/fc_common/fc_common/models.py:73`

`readings` is capped at 500 by ingest and `MAX_READINGS_PER_BATCH` is deliberately not a model
constraint (correctly, and tested), but `dtcs` is capped by **nothing**. A batch with one valid
reading and ~14,000 valid 5-character DTC codes passes the 413 check (`len(readings) == 1`), passes
every validator, stays under NATS' 1 MiB payload, and is published. The processor then loops
`for code in batch.dtcs: await cur.execute(UPSERT_DTC, ...)` inside a single transaction —
14,000 serial round-trips holding one pool connection and one write transaction open. That blows
`ack_wait` (30 s), so the message is redelivered while the first attempt is still running, up to
`max_deliver`, multiplying load across replicas; with no DLQ (A2's A-101) the batch is then dropped.
A fleet of such batches starves the pool and stalls real ingestion, backing up into A-006. Reachable
by any authenticated device, and a plausible *bug* rather than only an attack: a fault injector that
appends to a DTC list instead of replacing it produces exactly this shape.
**Fix:** `dtcs: list[str] = Field(default_factory=list, max_length=64)`. Mode 03 returns a handful;
64 is generous. The processor should independently batch the upserts (A2's A-112).
**Verify:** `TelemetryBatch.model_validate(batch(dtcs=["P0301"]*10000))` must raise.

### A-015 — the CN is extracted by substring search, not by parsing the DN
`services/ingest-api/app/identity.py:15-17, 36-47`

`_SUBJECT.search(header)` takes the first quoted subject anywhere in the header, `unquote()`
percent-decodes its contents (so `%2C` becomes a real comma and `%3D` a real `=`), and `_CN.search`
takes the first `CN=` occurrence in the result; the value is accepted with only `.strip()`.

Envoy's `SANITIZE_SET` does defeat a client-supplied XFCC, so the header is trustworthy and that
part of the model is sound. The residual risk is that *the certificate's own DN* is only partly
under our control: Envoy renders the subject with RFC2253 escaping, which escapes `,` and `"` but
**not** `=`, so an RDN whose value contains the literal text `CN=victim-car` can place a second
`CN=` into the string — and whether it wins depends on RDN ordering, which the issuer controls.
Plan §7.2's provisioning flow has fleet-api **sign a CSR**, and a CSR carries a requester-supplied
subject, so the attacker-influences-the-DN precondition is created by a flow about to be built.
Separately, `CN= ` yields an empty `vehicle_id` after `.strip()`, and `Header(default=None)` silently
takes the first value if the header is ever duplicated.
**Fix:** split the subject on unescaped commas and require an RDN whose key is exactly `CN`, taking
the first such component rather than the first `CN=` substring; drop the blanket `unquote()` (apply
RFC2253 unescaping within a component, not percent-decoding); reject empty/whitespace-only; and
validate against the same pattern added in A-002. When provisioning is built it must template the
subject from the vehicle_id rather than copying the CSR's.
**Verify:** `'Hash=x;Subject="OU=CN=victim-car,CN=sim-car-0"'` must yield `sim-car-0`;
`'Hash=x;Subject="CN= "'` must yield `None`; `'Hash=x;Subject="O=x%2CCN=victim,CN=sim-car-0"'` must
yield `sim-car-0`. The second and third fail today.

## LOW

- **A-016** `main.py:116-126` vs its own docstring at :7-9 — the 413 check does precede model
  validation as claimed (and cannot be bypassed into a 202), but it also precedes *all three*
  identity checks, while §6.1 orders them 1-3 (403) then 4 (413). The docstring asserts the ordering
  "is deliberate and documented in §6.1", citing a section that says the opposite. Small on its own —
  an unidentified caller learns the batch-size limit — but it is the structural reason the body is
  fully read and parsed before authentication, which enables A-003. Fix: move the identity block
  (:128-138) above the size check, keeping the size check ahead of `model_validate`; or amend §6.1
  and the docstring if the current order is preferred.
- **A-017** `requirements.txt:1-4` + `Dockerfile:2,11` — four direct deps pinned exactly, none of
  ~15 transitives, `fc_common` floats `pydantic>=2.7,<3`, base image is a floating tag, no
  `--require-hashes`. Two images built a month apart are not the same image. Manual CVE review
  (pip-audit/trivy absent): **no known exploitable CVE in the four pinned direct versions**. The
  exposure is entirely in what floats — sharpest is `h11`, pulled with only `>=0.8`, where
  < 0.16.0 carries CVE-2025-43859 (request-smuggling leniency in chunked terminators) whose
  preconditions are *precisely* this topology. Mitigating: `uvicorn[standard]` installs `httptools`,
  which uvicorn prefers over h11 — so the vulnerable parser is present but not in use, a property of
  an extras list rather than a decision. Fix: `pip-compile --generate-hashes`, install with
  `--require-hashes`, pin the base by digest, pin pydantic exactly per service. **(Merges with A3's
  A-219 — same class, four services.)**
- **A-018** `models.py:46-57`, `main.py:146-153, 178-179` — three tightness gaps. (a) `mil_on` and
  `dtc_count` are "bool, int" in §5.1 and spec'd 0-1 / 0-255 in `obd.py:37-38`, but `Reading.value`
  is a `float` range-checked only, so `mil_on=0.5` and `dtc_count=3.7` validate and persist;
  `alerts.evaluate` tests `value >= 1`, so `mil_on=0.9` stores a nonsense boolean *and* silently
  suppresses the DTC alert. (b) `_plausible_value` reads `info.data.get("metric")` and skips the
  range check when absent, making correctness depend on field declaration order — currently fine and
  `test_value_outside_j1979_range_rejected` would catch a reorder, so a note not a defect. (c) The
  400 log omits `batch_id` despite §9 requiring it, and the 202 path never inspects the PubAck, so a
  `duplicate: true` ack increments the counters as new data — meaning once A-005 makes dedup live, it
  will be invisible. **Positives recorded:** `obd.py` and the validators agree (every range matches
  §5.1, parametrised by `test_range_bounds_are_inclusive`), and because the formatter JSON-encodes
  every `extra` value (`logging.py:35`), device-controlled strings cannot inject into the log stream.
  Fix: an `integral: bool` on `MetricSpec`; convert `_plausible_value` to a `model_validator(mode=
  "after")`; add `batch_id` to the 400 log; count `ack.duplicate` separately.

## ACCEPTED-RISK

- **A-A01** `settings.py:22`, `docker-compose.yml:72` — `INGEST_ALLOW_INSECURE_IDENTITY=true` under
  Compose. Documented §16 step 3, remediated P2 by a config flip. Default is `False` (fail-safe), the
  manifest sets it `false` explicitly, and the path is confined to `_resolve_identity`. Adequate *for
  the risk the plan describes*. **Partial escalation:** the actual blast radius is larger than §16
  states, because the body's `vehicle_id` does not merely become an identity — it becomes a NATS
  subject (A-002 HIGH) and the body's `batch_id` becomes a NATS header (A-001 HIGH). Those two fixes
  are charset patterns in the shared model, independent of the flag and of P2, costing two lines —
  strictly cheaper than the plan assumes, so they should not wait for the flip.
- **A-A02** `main.py:128-138` — the revocation denylist (§6.1 step 2) is not implemented; ingest does
  steps 1, 3-7 and skips 2. Documented §7.2, named at §16 step 6, remediated P2. **Defensible and in
  fact better-supported than the plan claims:** the compensating control §7.2 relies on — short-lived
  device certs — is genuinely in place in the manifests, not merely planned
  (`csi.cert-manager.io/duration: 24h`, `renew-before: 8h`), so a stolen key is useless within 24 h;
  `001_init.sql:20` already carries `revoked_at` with a comment naming the consumer; and crucially
  **there is no revoke API yet to lie about it** (`fleet-api/app/main.py:15` states the provisioning
  endpoints are deliberately absent). That ordering is right — a `DELETE /devices/{id}/cert` that
  returned 200 while the cert kept working would be worse than no endpoint. Two notes for whoever
  builds it: `identity.cert_fp` is already parsed and lower-cased and is otherwise dead code, so the
  enforcement point is a dict lookup; and Envoy carries no CRL and **should not grow one** — the 24-hour
  lifetime is what makes CRL/OCSP unnecessary, exactly as §7.2 argues. **(B3's B-203 reaches a harsher
  verdict from the `cert_fp`-is-never-populated angle and proposes keying on `vehicle_id` instead —
  that is the better fix; see findings.md.)**
- **A-A03 → ESCALATE to MEDIUM** `main.py:56-66` vs §10/§12 — the plan accepts a single-replica NATS
  because "the project's redundancy story lives in JetStream's replay, not in database replication".
  That argument is partly **circular** as configured: replay requires the stream to still hold the
  data, and `discard: old` + `max_age: 24h` guarantee it does not, without surfacing when it stops.
  §3's Stage 3 exit criterion is "surviving a restart of `nats-0` **without data loss**" — a restart
  is survivable, but the acceptance of the SPOF rests on a replay guarantee the stream config quietly
  bounds, and nothing measures the bound (no Prometheus, no stream-bytes gauge, no PVC alert despite
  §12 calling for "Alert on PVC >70%"). Escalating because the remediation the plan leans on is weaker
  than stated and the fix is one enum value plus one gauge (A-006), not a redundancy project.
- **A-A04 → ESCALATE to MEDIUM** §9 / §11 P2 exit — not an accepted risk but an **unmet exit criterion
  for the phase this code is in**, recorded here because it changes the severity of several findings.
  Metrics are produced by every service and republished on a dedicated Envoy listener
  (`envoy.yaml:108-131`) with an `ingest-metrics` Service, but **nothing scrapes them**: no Prometheus,
  no `ServiceMonitor`, no `PrometheusRule`, and the only Grafana dashboard queries TimescaleDB
  exclusively for all eight panels. `ingest_batch_bytes` from §9 is not implemented at all, and
  `traceparent`/OpenTelemetry is entirely absent. So "no metric, no alert" in P-2 is not specific to
  stream discards — it is the state of the whole observability tier, which is why A-006, A-010 and
  A-012 are all unobservable rather than merely under-instrumented. **B3 owns this as B-207.** Also for
  the record: `tests/` contains only `unit/`, so the P2 exit criterion "contract matrix green in CI"
  cannot currently be met by anything in CI.

## Verdict on pre-seeded findings

**P-2 CONFIRMED.** Mechanism confirmed at `main.py:56-66`/:65. Units check out — nats-py converts
`max_age` and `duplicate_window` from seconds to nanoseconds in `StreamConfig.as_dict`, so
`settings.py:26-28` is correct as written; the bug is the policy, not the encoding.

*"No error, no metric, no alert" — confirmed, and worse than stated.* Eviction raises no error and
emits no advisory. Nothing polls `stream_info()`, nothing scrapes NATS `/jsz` or `/varz`, there is no
`ingest_batch_bytes` despite §9, and there is no Prometheus at all. The aggravating detail P-2 does
not mention: **the one signal that exists, `processor_consumer_pending`, *decreases* as messages are
evicted**, because eviction reduces `num_pending`. Loss is therefore not merely invisible, it is
actively **camouflaged as a healthy drain** — and because that same number is the KEDA trigger, KEDA
scales the processor **down** while data is being destroyed. After the fact the loss is
unreconstructable: `first_seq` has advanced, and the only cross-check requires the metrics pipeline
that does not exist.

*Partial correction to the stated trigger.* "Processor stalled on a slow DB" is not the shortest
path. (1) At 10 rows/s/vehicle, 50 vehicles produce ~500 readings/s ≈ 38-40 KB/s, so 4 GiB takes
roughly **30 hours** — meaning `max_age: 24h` (an independent, equally silent drop path) bites first
at the target fleet size. `max_bytes` only binds above roughly 60-70 vehicles, still inside the
project's own curve (at 500 vehicles the stream fills in ~3 h; at 5,000, ~18 min). (2) A *slow* DB
specifically does not stall the stream for a day: the processor naks with `delay=5` and
`max_deliver` is finite, so a DB outage destroys those messages through a different door — the absent
`TELEMETRY_DLQ`, which is A2's A-101. The `discard: old` door opens when the processor is **stopped**
(scaled to 0, crash-looping, ImagePullBackOff), or when inflow exceeds processing rate long enough.
The *shortest* path is not a stall at all: with no per-device rate limit (A-011) and no body cap
(A-003), one device with a valid certificate can fill 4 GiB in minutes, and `discard: old` then
evicts **every other vehicle's** unprocessed messages. That is the strongest argument for severity —
the blast radius of one misbehaving device is the whole fleet's unwritten data.

*Severity HIGH* from the publisher's seat (at 3-50 cars with a healthy processor nothing is lost
today, and the device buffer plus `readings_pk` keep the happy path honest) — but I do not contest
A2's CRITICAL for the combined consumer-side consequence; the composite is worse than either half.

*`DiscardPolicy.NEW` is strictly better, and the code for it already exists.* A publish that would
exceed `max_bytes` fails server-side; nats-py raises; `except Exception` at :164 already returns
**503 with `Retry-After: 5`** — which *is* §6.1 step 7's documented behaviour. So the plan already
specifies the behaviour that `discard: old` makes unreachable. The device then holds data in the
buffer it already has, and if the stall outlasts the buffer, loss happens at the edge where it **is**
counted (`DROPPED{reason="buffer_full"}`), with a visible 503 rate alongside. Loss moves from
unmeasurable to measured, and from the middle of the pipeline to its edge.

Honest costs: (1) it trades write-path availability for data integrity — if the processor is dead and
the stream full, ingestion returns 503 until messages age out or are consumed, so a partial silent
outage becomes a total visible one. For devices that buffer 30 minutes, 503 is correct for any stall
shorter than that and merely *honest* for anything longer. (2) Loss fairness inverts: `new` spreads
loss by arrival time where `old` deterministically destroys the data closest to being successfully
processed — the worst available choice. (3) It makes the 503 path hot; the sim tolerates that already,
but **A-008 must be fixed first** or in Kubernetes devices get connection resets instead of the 503.
(4) Migration is free — `discard` is updatable in place, so it applies on the next ingest rollout with
no stream recreation (unlike `storage`, which is immutable). (5) Keep `discard_new_per_subject` off,
or per-subject accounting reintroduces per-vehicle loss.

## Coverage

Reviewed line by line: all three `ingest-api/app/*.py`, its Dockerfile and requirements; all four
`fc_common/*.py` and its pyproject; `deploy/envoy/envoy.yaml` (156 lines); plus
`tests/unit/test_models.py` and `test_identity.py` for the gap analysis.

**Checked and found correct** (recorded so they are not re-reviewed): `allow_insecure_identity`
defaults False and is explicitly false in the manifest; the body's `vehicle_id` is compared against
the CN and never used as the identity; whole-batch rejection precedes publish so a 400 writes zero
rows; 413 genuinely precedes model validation and cannot be bypassed into a 202; `Retry-After` is set
on the 503; `/healthz` deliberately avoids NATS; the publish does have `timeout=5`; nats-py's
seconds→nanoseconds conversion makes `settings.py:26-28` correct; `extra="forbid"` on both models
with a test; every range in `obd.py` matches §5.1 and `in_range` agrees with the validator (NaN and
±inf rejected by the range comparison); `json.dumps` in the log formatter prevents log injection from
device-controlled strings; `setup()` runs after uvicorn's `dictConfig` so the JSON formatter wins;
Envoy's `require_client_certificate: true` with the `transport_socket` correctly scoped to the filter
chain rather than the listener, `SANITIZE_SET`, empty `internal_address_config`, TLS 1.2 floor, both
observability routes using exact `path:` matches (so `/quitquitquit` is unreachable from the pod
network), admin bound to loopback; and the trust chain is sound — server cert is `server auth` only,
device certs `client auth` only, and the sim uses `ssl.create_default_context()` so hostname
verification and `CERT_REQUIRED` are both on, meaning server impersonation needs a mis-issuance
rather than a configuration slip.

Could not assess: nats-py's exact header/subject serialisation for A-001/A-002 (`nats` not importable,
installing forbidden — both findings stand on input-validation grounds with source locations and a
runtime recipe given); whether Envoy enforces the `clientAuth` EKU on downstream certs (not
determinable from config, and it changes no finding since issuance already separates usages); any
runtime behaviour (no containers, no kubectl, no Envoy run, stopped Compose stack untouched) — except
the A-007 `UnicodeDecodeError`/`RecursionError` repros, which were run locally in plain Python;
`ruff`/`mypy`/`shellcheck`/`pip-audit`/`trivy` all absent, so style, typing and CVE review are manual
and A-017's analysis should be re-run with `pip-audit` once available.

**Test gaps in my slice, prioritised.** (1) **There is no test of ingest's HTTP layer at all** — no
`test_ingest_contract.py` exists, so every §8.1 status code is unverified in CI. FastAPI's
`TestClient` plus a stub assigned to `app.main._js` covers it in-process in under a second: 501
readings with no XFCC → 413; CN `sim-car-0` with body `sim-car-1` → 403 **and** `publish` not called;
`coolant_temp=9999` → 400 and `publish` not called; a stub whose `publish` raises → 503 with
`Retry-After: 5`; success → 202 with `publish` called on subject `TELEMETRY.sim-car-0` and
`headers["Nats-Msg-Id"] == batch_id`. (2) **An Envoy-config assertion test** — `yaml.safe_load` the
file and assert `require_client_certificate is True`, `forward_client_cert_details ==
"SANITIZE_SET"`, that the telemetry filter chain has a `transport_socket`, and that no route on the
`envoy_admin` cluster uses a `prefix` match. The repo proves the config *parses* and asserts nothing
about it being *secure*; this catches the single most catastrophic regression in the system, offline,
in milliseconds. (3) Injection cases for A-001/A-002. (4) Malformed-JSON variants for A-007 (both 500
today). (5) `ts` bounds (A-004) and `dtcs` length (A-014). (6)
`test_settings.py::test_insecure_identity_defaults_false`. (7) The `test_identity.py` cases in A-015,
plus a duplicated-XFCC-header case.
