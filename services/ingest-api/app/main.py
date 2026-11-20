"""ingest-api — the only way telemetry enters FleetController.

Implements POST /v1/telemetry exactly as specified in the API contract:
202 accepted · 400 whole batch rejected · 403 identity mismatch ·
413 over 500 readings or over the 1 MiB body cap ·
503 + Retry-After when the buffer is unavailable.

The ordering of those checks is deliberate and documented in
docs/TECHNICAL_PLAN.md §6.1. In particular the size check precedes model
validation, so an over-long batch yields 413 rather than 400.
"""

import asyncio
import json
import time
from contextlib import asynccontextmanager

import nats
from fastapi import FastAPI, Header, Request, Response
from fastapi.responses import JSONResponse
from nats.js.api import DiscardPolicy, StorageType, StreamConfig
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from pydantic import ValidationError

from app.identity import Identity, from_xfcc
from app.settings import settings
from fc_common import TelemetryBatch
from fc_common.logging import setup

log = setup("ingest-api")

REQUESTS = Counter(
    "ingest_requests_total", "Telemetry requests by outcome", ["status"]
)
READINGS = Counter("ingest_readings_total", "Readings accepted and published")
PUBLISH_SECONDS = Histogram(
    "ingest_publish_duration_seconds", "Time to publish a batch to JetStream"
)
# Named in TECHNICAL_PLAN §9 and previously not implemented. Buckets bracket
# the real shape: a one-reading batch is ~130 B, a full 500-reading batch
# ~36 KB, and the top bucket is the hard cap enforced in post_telemetry.
BATCH_BYTES = Histogram(
    "ingest_batch_bytes",
    "Size in bytes of accepted telemetry batch bodies",
    buckets=(256, 1024, 4096, 16384, 65536, 262144, 1048576),
)
# Readiness no longer depends on NATS (see readyz), so this is the signal to
# alert on: 1 while JetStream is usable, 0 otherwise.
NATS_CONNECTED = Gauge(
    "ingest_nats_connected", "1 when the JetStream connection is usable, else 0"
)
# `discard: new` makes backpressure visible as a 503 rate, but only these two
# answer "how close to max_bytes are we" — the question nothing could answer
# while the stream silently evicted unacked messages instead.
STREAM_BYTES = Gauge(
    "jetstream_stream_bytes", "Bytes currently stored in the stream", ["stream"]
)
STREAM_MESSAGES = Gauge(
    "jetstream_stream_messages",
    "Messages currently stored in the stream",
    ["stream"],
)

NATS_ERRORS = Counter(
    "ingest_nats_errors_total",
    "NATS client errors, including the ones whose log line was suppressed",
)

_nc: nats.NATS | None = None
_js = None
_maintainer: asyncio.Task | None = None

# Rate-limiter state for _log_nats_problem. Module-level rather than a class
# because there is exactly one NATS connection per process.
_nats_problem_logged_at = 0.0
_nats_problems_suppressed = 0


def _log_nats_problem(msg: str, exc: BaseException) -> None:
    """Log at most one NATS problem per interval, and count the rest.

    nats-py's default `error_cb` is
    `_logger.error("nats: encountered error", exc_info=ex)` — a full traceback
    for every failed reconnect. With `reconnect_time_wait=1` that is one
    traceback per second per replica through our root JSON handler: ~86k
    records/day at ~1.5 KB each, roughly 130 MB/day/replica of identical text,
    onto the same node disk the Envoy access log now writes to.

    What makes that worth fixing rather than tolerating is that A-008 removed
    the thing which used to bound it. Before, a pod with NATS down
    CrashLoopBackOff'd, so the spam was capped by the restart; now the pod
    stays up and serves 503s correctly, so the volume is unbounded in
    *duration* rather than merely high in rate.

    Nothing is lost by suppressing: `ingest_nats_errors_total` counts every
    occurrence, and each emitted line carries how many it stands for. The
    first problem of an outage keeps its traceback, because that is the one
    that tells you what broke.
    """
    global _nats_problem_logged_at, _nats_problems_suppressed
    NATS_ERRORS.inc()

    now = time.monotonic()
    first = _nats_problem_logged_at == 0.0
    if not first and now - _nats_problem_logged_at < settings.nats_error_log_seconds:
        _nats_problems_suppressed += 1
        return

    suppressed, _nats_problems_suppressed = _nats_problems_suppressed, 0
    _nats_problem_logged_at = now
    log.warning(
        msg,
        extra={
            "nats_url": settings.nats_url,
            "error": str(exc) or type(exc).__name__,
            "suppressed": suppressed,
        },
        exc_info=exc if first else None,
    )


async def _on_nats_error(exc: Exception) -> None:
    """nats-py's error_cb. Replaces its once-per-second traceback."""
    _log_nats_problem("nats error", exc)


def _stream_config() -> StreamConfig:
    """The TELEMETRY stream as this service declares it.

    A function rather than a literal so a test can assert the posture fields
    without a broker.
    """
    return StreamConfig(
        name=settings.stream_name,
        subjects=[f"{settings.subject_prefix}.*"],
        storage=StorageType.FILE,
        max_age=settings.stream_max_age_seconds,
        max_bytes=settings.stream_max_bytes,
        # Deduplicates sim retries after a 503: a replayed batch carries the
        # same Nats-Msg-Id and is silently dropped inside this window (§6.2).
        duplicate_window=settings.stream_duplicate_window_seconds,
        # Refuse the newest message rather than delete the oldest unacked one.
        # `discard: old` resolved backpressure by destroying data no consumer
        # had processed yet, returned a normal PubAck so the device deleted its
        # buffered copy, and made `processor_consumer_pending` *fall* while
        # loss was happening — camouflaged as a healthy drain, and the KEDA
        # trigger scaled the processor down mid-loss. With `new`, a publish that
        # would exceed max_bytes fails server-side, the 503 + Retry-After path
        # below handles it, and that is already the documented behaviour
        # (§6.1 step 7). Loss moves to the device's edge where it is counted.
        discard=DiscardPolicy.NEW,
        # Stated rather than left to the server default. A batch_id carrying
        # CRLF could otherwise inject `Nats-Rollup: all` into the publish
        # header block and purge the whole stream; the charset pattern on
        # batch_id is the real fix, and these two mean the server refuses it
        # even if that pattern is ever loosened. deny_purge also stops an
        # accidental `nats stream purge` from discarding unprocessed telemetry.
        #
        # ⚠ deny_purge is a ONE-WAY DOOR, and the cost lands on the state
        # `discard: new` above makes reachable. nats-server refuses a stream
        # update that turns DenyPurge from true back to false, so once any
        # environment has run this code, `nats stream purge TELEMETRY` is gone
        # for good — and purge is the operator's big hammer for exactly the
        # "stream at max_bytes, ingest 503ing every device" state. The
        # survivable recoveries become raising max_bytes (updatable in place,
        # though A-009 means the next ingest rollout reverts it) or deleting
        # and recreating the stream. A second consequence: if anyone reverts
        # this line to False, _declare()'s update_stream fallback gets a server
        # rejection with nothing after it, so _connect_jetstream raises forever
        # and ingest answers 503 permanently with one WARNING as the only clue.
        #
        # Kept deliberately — A1 filed it and still wants it — but UNVERIFIED:
        # confirming the true->false rejection needs a live nats-server, which
        # no one in this review has had. Carried in REPORT.md §6.
        allow_rollup_hdrs=False,
        deny_purge=True,
    )


def _dlq_stream_config() -> StreamConfig:
    """The dead-letter stream TECHNICAL_PLAN §6.2 specifies and nothing created.

    Declared here because this is where stream topology lives — the processor
    is a consumer and should not have to own a declaration — but the *producer*
    is the processor (A2's A-101: publish the raw payload to TELEMETRY_DLQ and
    `term()` immediately, rather than naking a poison batch until `max_deliver`
    silently drops it). Declaring it from both services would be harmless and
    idempotent; declaring it from neither is what the plan currently gets.

    `TELEMETRY_DLQ` is a single subject token and so does not overlap the
    `TELEMETRY.*` filter above; the two streams cannot capture each other's
    messages.

    Policy notes, flagged for whoever implements the consumer side:
    `discard: old` is deliberately the opposite of the main stream's. A full
    DLQ must never make the DLQ publish fail, because the processor's only
    remaining option then is to nak a message it has already decided is
    poison — wedging the consumer on the exact batch the DLQ exists to get out
    of the way. Dropping the oldest already-recorded failure is the cheaper
    loss. Sized small for the same reason: a DLQ that can grow to the main
    stream's 4 GiB is competing with live telemetry for the same 5Gi PVC.
    """
    return StreamConfig(
        name=settings.dlq_stream_name,
        subjects=[settings.dlq_subject],
        storage=StorageType.FILE,
        max_age=settings.dlq_max_age_seconds,
        max_bytes=settings.dlq_max_bytes,
        discard=DiscardPolicy.OLD,
        allow_rollup_hdrs=False,
        # Unlike TELEMETRY, a DLQ is meant to be drained by hand once the
        # payloads have been looked at, so purge stays available.
        deny_purge=False,
    )


async def _declare(js, config: StreamConfig) -> None:
    """Create the stream, or bring an existing one up to this config."""
    try:
        await js.add_stream(config=config)
        log.info("stream created", extra={"stream": config.name})
    except Exception:
        await js.update_stream(config=config)
        log.info("stream updated", extra={"stream": config.name})


async def _connect_jetstream() -> None:
    """Connect to NATS and declare TELEMETRY and TELEMETRY_DLQ.

    Declaring the streams here rather than in a separate init job keeps the
    topology in one place and makes it idempotent across restarts.
    """
    global _nc, _js, _nats_problem_logged_at
    nc = await nats.connect(
        settings.nats_url,
        name="ingest-api",
        max_reconnect_attempts=-1,  # reconnect forever; 503s cover the gap
        reconnect_time_wait=1,
        # Without this, nats-py logs a traceback per failed reconnect for as
        # long as the outage lasts. See _log_nats_problem.
        error_cb=_on_nats_error,
    )
    try:
        js = nc.jetstream()
        await _declare(js, _stream_config())
        await _declare(js, _dlq_stream_config())
    except Exception:
        # Never leave a half-initialised connection behind for the retry to
        # inherit, or every failed stream declaration leaks a socket.
        await nc.close()
        raise
    _nc, _js = nc, js
    # Arm the rate limiter again, so the *next* outage gets its traceback
    # rather than being silenced by the previous one's timestamp.
    _nats_problem_logged_at = 0.0


async def _drop_connection() -> None:
    global _nc, _js
    nc, _nc, _js = _nc, None, None
    if nc is not None:
        try:
            await nc.close()
        except Exception:  # pragma: no cover - teardown is best-effort
            pass


async def _refresh_stream_gauges(js) -> None:
    """Publish stream occupancy so `discard: new` backpressure is predictable.

    Takes the handle rather than reading the global: the global can be cleared
    by the reconnect path between the caller's check and this call, and a
    gauge refresh is not worth an AttributeError in the maintainer loop.
    """
    info = await js.stream_info(settings.stream_name)
    STREAM_BYTES.labels(stream=settings.stream_name).set(info.state.bytes)
    STREAM_MESSAGES.labels(stream=settings.stream_name).set(info.state.messages)


async def _maintain_jetstream() -> None:
    """Own the NATS connection out of band of the HTTP server.

    `lifespan` used to await the connect, and because `max_reconnect_attempts`
    is -1 nats-py never retires a server, so the initial connect retries
    indefinitely rather than raising: with NATS down at pod start uvicorn never
    bound, `/healthz` never answered, and the liveness probe CrashLoopBackOff'd
    a pod whose only problem was a dependency. Compose hid that behind
    `depends_on: service_healthy`; Kubernetes has no such ordering.

    Connecting here lets the app serve immediately and answer 503 +
    Retry-After (§6.1 step 7) until JetStream is actually usable, which is also
    what makes `/healthz`'s docstring true.
    """
    while True:
        if _nc is not None and _nc.is_closed:
            # nats-py owns recovery while the client is merely *disconnected*
            # (max_reconnect_attempts=-1 above). A *closed* client never comes
            # back, and without this the maintainer would poll a dead handle
            # forever while every request answered 503 until someone noticed
            # and restarted the pod — trading the old CrashLoopBackOff for a
            # quieter, longer outage.
            log.warning("nats connection closed; reconnecting")
            await _drop_connection()

        if _js is None:
            try:
                await _connect_jetstream()
                log.info("jetstream ready", extra={"nats_url": settings.nats_url})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                await _drop_connection()
                # Through the same rate limiter as nats-py's own callback:
                # during an outage both fire, and one WARNING a minute for the
                # pair is the useful signal.
                _log_nats_problem(
                    "jetstream unavailable; answering 503 until it returns", exc
                )

        js, nc = _js, _nc
        connected = js is not None and nc is not None and nc.is_connected
        NATS_CONNECTED.set(1 if connected else 0)
        if connected:
            try:
                await _refresh_stream_gauges(js)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # A stale gauge is not a reason to tear down a working
                # connection; nats-py's own reconnect loop owns that.
                log.warning("stream_info failed", exc_info=exc)

        await asyncio.sleep(settings.nats_poll_seconds)


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _maintainer

    if settings.allow_insecure_identity:
        # The per-batch `verified` field on the accept path answers "was *this*
        # batch verified". It structurally cannot answer "is the flag armed",
        # because if every device happens to present a valid certificate the
        # insecure branch is never taken and every line reads verified: true —
        # indistinguishable from the flag being off. This is the only signal
        # that the most security-relevant setting in the service is enabled.
        log.warning(
            "insecure identity is ENABLED: a request with no client "
            "certificate will be trusted with the vehicle_id in its own body",
            extra={"allow_insecure_identity": True},
        )

    NATS_CONNECTED.set(0)
    _maintainer = asyncio.create_task(_maintain_jetstream(), name="jetstream")
    try:
        yield
    finally:
        _maintainer.cancel()
        try:
            await _maintainer
        except asyncio.CancelledError:
            pass
        _maintainer = None
        NATS_CONNECTED.set(0)
        # Before A-008 the app could not finish startup without a live
        # connection, so an unguarded drain() was safe. Now it can shut down
        # while NATS has never been reachable, or is mid-reconnect, and
        # draining a closed connection raises — which would turn a clean
        # SIGTERM into a non-zero exit and a confusing event on every rollout
        # that happens to overlap a NATS outage.
        if _nc is not None and _nc.is_connected:
            try:
                await _nc.drain()
            except Exception as exc:  # pragma: no cover - shutdown is best-effort
                log.warning("drain failed", exc_info=exc)
        else:
            await _drop_connection()


app = FastAPI(title="FleetController ingest", version="0.1.0", lifespan=lifespan)


def _reject(status: int, detail: str, headers: dict | None = None) -> JSONResponse:
    REQUESTS.labels(status=str(status)).inc()
    return JSONResponse({"detail": detail}, status_code=status, headers=headers or {})


def _resolve_identity(xfcc: str | None, claimed: str | None) -> Identity | None:
    """Decide who is talking to us. See app/identity.py for the rule."""
    identity = from_xfcc(xfcc)
    if identity is not None:
        return identity
    if settings.allow_insecure_identity and claimed:
        # Stage 0 only. P2 removes this branch along with the setting.
        return Identity(vehicle_id=claimed, cert_fp=None, verified=False)
    return None


@app.post("/v1/telemetry")
async def post_telemetry(
    request: Request,
    x_forwarded_client_cert: str | None = Header(default=None),
) -> Response:
    # Decide on the declared length before awaiting a single byte. Starlette
    # accumulates chunks in a list and then joins them, so the bytes exist
    # twice before json.loads sees them and again as Python objects; against a
    # 256Mi container limit one ~80 MB body OOMKills the pod, and in a loop it
    # holds every replica in a restart loop. The readings cap further down runs
    # after the document has been materialised, so it protects no memory at
    # all. NATS' own max_payload is 1 MiB, so nothing above this cap could have
    # been published anyway.
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            length = int(declared)
        except ValueError:
            return _reject(400, "malformed Content-Length")
        if length > settings.max_body_bytes:
            return _reject(
                413,
                f"body of {length} bytes exceeds the "
                f"{settings.max_body_bytes}-byte limit",
            )

    # A chunked request carries no Content-Length, and a declared length is
    # only a claim, so cap what actually arrives as well.
    chunks: list[bytes] = []
    received = 0
    async for chunk in request.stream():
        received += len(chunk)
        if received > settings.max_body_bytes:
            return _reject(
                413, f"body exceeds the {settings.max_body_bytes}-byte limit"
            )
        chunks.append(chunk)
    raw = b"".join(chunks)

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError as exc:
        return _reject(400, f"malformed JSON: {exc.msg}")
    if not isinstance(payload, dict):
        return _reject(400, "body must be a JSON object")

    # 413 before 400: the size cap is checked on the raw payload so an
    # oversized batch is rejected for being oversized, not for failing
    # validation. Counting here also avoids validating 10k readings to then
    # discard them.
    readings = payload.get("readings")
    if isinstance(readings, list) and len(readings) > settings.max_readings_per_batch:
        return _reject(
            413,
            f"{len(readings)} readings exceeds the "
            f"{settings.max_readings_per_batch} per-batch limit",
        )

    identity = _resolve_identity(x_forwarded_client_cert, payload.get("vehicle_id"))
    if identity is None:
        return _reject(403, "no verified client certificate")

    # The body's vehicle_id is a claim; the certificate is the identity.
    if payload.get("vehicle_id") != identity.vehicle_id:
        log.warning(
            "identity mismatch",
            extra={"cert_cn": identity.vehicle_id, "claimed": payload.get("vehicle_id")},
        )
        return _reject(403, "vehicle_id does not match client certificate CN")

    try:
        batch = TelemetryBatch.model_validate(payload)
    except ValidationError as exc:
        # The contract rejects the whole batch, not the offending reading: for
        # a fleet you control, failing loudly beats silently dropping fields.
        first = exc.errors()[0]
        log.info(
            "batch rejected",
            extra={
                "vehicle_id": identity.vehicle_id,
                "errors": len(exc.errors()),
                "first": f"{'.'.join(str(p) for p in first['loc'])}: {first['msg']}",
            },
        )
        return _reject(400, f"invalid batch ({len(exc.errors())} errors)")

    js = _js
    if js is None:
        # The background maintainer has not connected yet, or NATS went away.
        # Readiness no longer hides this behind an empty endpoint list, so the
        # device gets the contracted 503 and holds the data in the buffer it
        # already has.
        log.warning(
            "jetstream not connected",
            extra={"vehicle_id": batch.vehicle_id, "batch_id": batch.batch_id},
        )
        return _reject(
            503,
            "telemetry buffer unavailable",
            {"Retry-After": str(settings.retry_after_seconds)},
        )

    subject = f"{settings.subject_prefix}.{batch.vehicle_id}"
    try:
        with PUBLISH_SECONDS.time():
            await js.publish(
                subject,
                raw,
                headers={"Nats-Msg-Id": batch.batch_id},
                timeout=5,
            )
    except Exception as exc:
        # JetStream unavailable or at its limits. Tell the device to come back,
        # and let its store-and-forward buffer hold the data meanwhile.
        log.error(
            "publish failed",
            extra={"vehicle_id": batch.vehicle_id, "batch_id": batch.batch_id},
            exc_info=exc,
        )
        return _reject(
            503,
            "telemetry buffer unavailable",
            {"Retry-After": str(settings.retry_after_seconds)},
        )

    REQUESTS.labels(status="202").inc()
    READINGS.inc(len(batch.readings))
    BATCH_BYTES.observe(len(raw))
    # The success path was the one outcome with no attributable line anywhere.
    # Envoy's access log cannot carry batch_id (it never sees the body) and
    # uvicorn's cannot either — and its peer address is always 127.0.0.1,
    # because the sidecar is the client. So without this, §9's "vehicle_id and
    # batch_id on every line" held for four of five outcomes and failed on the
    # only one that happens in normal operation, leaving batch_id — the single
    # thing that lets one batch be followed across all seven hops — absent
    # from the pipeline's first hop.
    log.info(
        "batch accepted",
        extra={
            "vehicle_id": batch.vehicle_id,
            "batch_id": batch.batch_id,
            "readings": len(batch.readings),
            "bytes": len(raw),
            "subject": subject,
            # The one operational distinction the identity model makes and
            # nothing recorded: an mTLS-verified 202 was byte-for-byte
            # indistinguishable from one accepted through the Stage 0 insecure
            # fallback (A-013).
            "verified": identity.verified,
        },
    )
    return Response(status_code=202)


@app.get("/healthz")
async def healthz() -> dict:
    """Liveness: the process is up. Deliberately does not touch NATS."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> Response:
    """Readiness: this process can accept and answer requests.

    Deliberately independent of NATS. ingest is a NodePort Service, so failing
    readiness during a NATS outage empties the NodePort's endpoint list and
    kube-proxy *rejects* the connection: the device gets a TCP reset instead of
    the 503 + Retry-After the contract promises, the server-side 503 counter
    never increments, and the HPA cannot scale on all-NotReady pods. The 503
    belongs in the response, not in the endpoint list.

    NATS health is reported by the `ingest_nats_connected` gauge and by the 503
    rate on `ingest_requests_total`; alert on those, not on readiness.
    """
    return JSONResponse({"status": "ok"})


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
