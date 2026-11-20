"""vehicle-sim — one simulated car, one process.

Stands in for an OBD-II dongle until real hardware exists. Two jobs beyond
generating plausible data:

  * store-and-forward — buffers locally when ingest is unreachable or returns
    503, then backfills. This is what makes "durable buffer; replay after
    failures" something you can demonstrate by killing NATS for two minutes.
  * correct retry semantics — 503/429/5xx and network errors are retried;
    400 is not. Retrying a malformed batch forever is a poison-pill livelock,
    so a rejected batch is dropped and counted.

Sampling and forwarding are **two tasks**, not one loop. They used to share a
coroutine, which meant the backoff ladder (up to 36 s per step) and the POST
timeout blocked sample generation: a 60 s outage spent roughly 61 s asleep
against 12 s sampling, so about 80% of the readings in the "gap" were never
created at all. A store-and-forward buffer can only backfill a timeline that
was recorded; the split is what makes the §6.5 demo claim literally true.
"""

import asyncio
import random
import signal
import time
import uuid
from collections import deque
from datetime import datetime, timezone

import httpx
from prometheus_client import Counter, Gauge, start_http_server

from app.identity import cert_stamp, refresh_claim, resolve_vehicle_id, tls_kwargs
from app.model import Vehicle
from app.settings import settings
from fc_common.logging import setup

log = setup("vehicle-sim")

SENT = Counter("sim_readings_sent_total", "Readings accepted by ingest")
DROPPED = Counter("sim_readings_dropped_total", "Readings dropped", ["reason"])
POSTS = Counter("sim_posts_total", "Telemetry POSTs by status", ["status"])
BUFFERED = Gauge("sim_buffer_readings", "Readings held in the forward buffer")

# NOTE (A-325, comment half — the finding stays open): these four counters are
# exported on :9101 and **nothing scrapes them in either environment**. There is
# no Prometheus server, no scrape_configs, no ServiceMonitor and no
# prometheus.io/scrape anywhere in the repo, and under Compose port 9101 is not
# even published. Treat them as exported-but-not-collected.
#
# This comment makes the file truthful; it does not make the counters
# observable, which is the half that matters. sim_readings_dropped_total is the
# only signal separating "the fleet is healthy" from "we are quietly discarding
# 20,000 readings per car" (A-306, A-311, A-338), so until a scraper exists a
# sim stuck dropping every batch on a 413 is indistinguishable from a healthy
# one. §9 names these exact metrics and says to build this in Stage 0.

_shutdown = asyncio.Event()

# A wall-clock delta larger than this is a suspended process, not a car. A
# laptop resuming from sleep, or a debugger breakpoint, must not teleport the
# drive cycle forward by an hour in a single step.
MAX_STEP_SECONDS = 5.0


async def _sleep(seconds: float) -> None:
    """Sleep, but wake immediately on shutdown."""
    if seconds <= 0:
        return
    try:
        await asyncio.wait_for(_shutdown.wait(), timeout=seconds)
    except asyncio.TimeoutError:
        pass


def retry_after_seconds(response: httpx.Response) -> float | None:
    """Parse `Retry-After` defensively, returning None when it is unusable.

    RFC 7231 allows an HTTP-date as well as a delay in seconds, and nothing
    stops an intermediary — Envoy, ingress-nginx, anything added later — sending
    one. `float("Wed, 21 Oct 2026 07:28:00 GMT")` raises ValueError, and that
    exception used to propagate out of `run()` and terminate the process: with no
    restart policy under Compose, that car was gone for the rest of the run and
    nothing said so. A header we cannot read means "fall back to our own
    backoff", never "die".
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        wait = float(raw)
    except (TypeError, ValueError):
        log.warning(
            "unparseable Retry-After, using local backoff",
            extra={"retry_after": str(raw)[:64]},
        )
        return None
    # Negative and NaN are both nonsense; inf is clamped by retry_max_seconds.
    if wait < 0 or wait != wait:
        return None
    return wait


class Forwarder:
    """Bounded ring buffer plus the POST loop."""

    def __init__(self, vehicle_id: str):
        self.vehicle_id = vehicle_id
        self.buffer: deque[dict] = deque(maxlen=settings.buffer_max_readings)
        self.backoff = settings.retry_base_seconds
        # Set whenever readings land, so forward_loop can wait rather than poll.
        # A poll interval would be added straight onto the end-to-end latency
        # that §14 calls the most transferable lesson of Stage 0.
        self.ready = asyncio.Event()
        # (batch_id, chunk length) for a chunk that came back retryable. See
        # _batch_id_for().
        self._retry: tuple[str, int] | None = None

    def add(self, readings: list[dict]) -> None:
        overflow = len(self.buffer) + len(readings) - self.buffer.maxlen
        if overflow > 0:
            # deque drops the oldest automatically; count it so the loss is
            # visible in Grafana rather than silent.
            DROPPED.labels(reason="buffer_full").inc(overflow)
            # Eviction takes readings off the *left*, which is exactly where a
            # re-queued chunk sits, so a held batch_id no longer describes the
            # head of the buffer. Forget it rather than reuse it for different
            # content.
            self._retry = None
        self.buffer.extend(readings)
        BUFFERED.set(len(self.buffer))
        if self.buffer:
            self.ready.set()

    def _batch_id_for(self, chunk: list[dict]) -> str:
        """The `batch_id` to send this chunk under.

        Minted **once per chunk and kept across retries**. ingest publishes the
        batch to JetStream with `Nats-Msg-Id: batch_id`, and that header is one
        of the three exactly-once mechanisms plan §6.2 names. Re-rolling
        `uuid4()` on every attempt — which is what this did — made the dedup
        window inert: the same 500 readings re-sent after a 503 arrived with a
        new identity and deduplicated against nothing.

        Reuse is keyed on the chunk length because the re-queued chunk is back at
        the head of the buffer, so an identically-sized chunk is the same
        readings. A different length means the body differs (more readings
        arrived, or the oldest were evicted) and deserves a fresh id; the
        `readings_pk` unique index is the backstop for any duplicate rows that
        causes.
        """
        if self._retry is not None and self._retry[1] == len(chunk):
            return self._retry[0]
        return uuid.uuid4().hex

    def _requeue(self, chunk: list[dict], batch_id: str) -> None:
        """Put a chunk back at the head, order and batch_id intact.

        `extendleft(reversed(chunk))` is the only arrangement that restores the
        original order — `extendleft(chunk)` would reverse it. tests/unit/
        test_sim_forwarder.py pins this.
        """
        self.buffer.extendleft(reversed(chunk))
        self._retry = (batch_id, len(chunk))
        BUFFERED.set(len(self.buffer))

    async def flush(self, client: httpx.AsyncClient, dtcs: list[str]) -> int:
        """Send buffered readings, oldest first, in contract-sized batches.

        Returns the number of POSTs made. Stops after
        `settings.max_batches_per_flush` chunks even when more is buffered, so
        recovery is a paced backfill: the first 202 after an outage resets the
        backoff, and without the cap this loop fired up to 40 back-to-back
        500-reading POSTs with no pacing. Across 50 sims that is a million
        readings at a just-recovered ingest, i.e. the fastest route back into
        503 and a self-sustaining oscillation.
        """
        sent = 0
        while self.buffer and not _shutdown.is_set():
            if sent >= settings.max_batches_per_flush:
                return sent

            chunk = [
                self.buffer.popleft()
                for _ in range(min(settings.max_readings_per_batch, len(self.buffer)))
            ]
            batch_id = self._batch_id_for(chunk)
            body = {
                "batch_id": batch_id,
                "vehicle_id": self.vehicle_id,
                "readings": chunk,
                "dtcs": dtcs,
            }

            try:
                response = await client.post(settings.ingest_url, json=body, timeout=10)
            except httpx.HTTPError as exc:
                log.warning(
                    "post failed", extra={"err": str(exc), "batch_id": batch_id}
                )
                POSTS.labels(status="network_error").inc()
                self._requeue(chunk, batch_id)
                await self._back_off()
                return sent

            sent += 1
            POSTS.labels(status=str(response.status_code)).inc()

            if response.status_code == 202:
                SENT.inc(len(chunk))
                self.backoff = settings.retry_base_seconds
                self._retry = None
                BUFFERED.set(len(self.buffer))
                continue

            if response.status_code in (429, 503) or response.status_code >= 500:
                # Retryable. Put the chunk back and respect Retry-After.
                self._requeue(chunk, batch_id)
                await self._back_off(retry_after_seconds(response))
                return sent

            # 400 / 403 / 413 are the device's fault and will not improve on
            # retry. Drop, count, and keep the pipeline moving.
            log.error(
                "batch rejected, dropping",
                extra={
                    "status": response.status_code,
                    "vehicle_id": self.vehicle_id,
                    "batch_id": batch_id,
                    "readings": len(chunk),
                    "detail": response.text[:200],
                },
            )
            DROPPED.labels(reason=f"http_{response.status_code}").inc(len(chunk))
            self._retry = None
            BUFFERED.set(len(self.buffer))
        return sent

    async def _back_off(self, hint: float | None = None) -> None:
        if hint is not None:
            wait = min(hint, settings.retry_max_seconds)
        else:
            # Decorrelated jitter: a uniform draw across the whole
            # [base, backoff] window rather than +-20% of wherever the ladder
            # happens to be. The old +-20% meant 50 sims pinned at the 30 s
            # ceiling re-converged into a 12-second window and retried together;
            # this spreads them over the full ladder instead. Drawn from the
            # module-global `random`, which is independently seeded per process —
            # the per-vehicle random.Random(vehicle_id) in run() deliberately
            # does not feed it, or every sim would jitter identically.
            ceiling = max(
                settings.retry_base_seconds,
                min(self.backoff, settings.retry_max_seconds),
            )
            wait = random.uniform(settings.retry_base_seconds, ceiling)
        self.backoff = min(self.backoff * 2, settings.retry_max_seconds)
        log.info("backing off", extra={"seconds": round(wait, 1)})
        await _sleep(wait)


async def _wait_for_work(forwarder: Forwarder) -> None:
    """Block until there is something to send, or we are shutting down."""
    waiters = [
        asyncio.ensure_future(forwarder.ready.wait()),
        asyncio.ensure_future(_shutdown.wait()),
    ]
    try:
        await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
    finally:
        for waiter in waiters:
            waiter.cancel()


async def sample_loop(car: Vehicle, forwarder: Forwarder) -> None:
    """Generate readings. Never blocks on the network — that is the whole point."""
    period = 1.0 / settings.sample_hz
    samples_per_batch = max(1, int(settings.batch_seconds * settings.sample_hz))

    pending: list[dict] = []
    samples_taken = 0
    # Seeded one period back so the first step advances the model by a period
    # rather than by zero.
    last = time.monotonic() - period

    while not _shutdown.is_set():
        now = time.monotonic()
        dt = min(max(now - last, 0.0), MAX_STEP_SECONDS)
        last = now

        # Measured wall clock, not the nominal period: model time has to track
        # the timestamps the readings carry. Advancing by one `period` per
        # iteration regardless of real time is what used to desynchronise the
        # drive cycle from datetime.now() after a stall — the car teleported.
        car.step(dt)

        if settings.fault != "none" and car.elapsed >= settings.fault_after_seconds:
            if not car.fault_active:
                log.warning("injecting fault", extra={"fault": settings.fault})
            car.fault_active = True

        ts = datetime.now(timezone.utc).isoformat()
        pending.extend(
            {"ts": ts, "metric": metric, "value": value}
            for metric, value in car.sample().items()
        )

        samples_taken += 1
        if samples_taken >= samples_per_batch:
            samples_taken = 0
            if pending:
                forwarder.add(pending)
                pending = []
            # Renew the ordinal lease from the batch boundary, outside the
            # `if pending`: under the flatline fault sample() returns {} forever,
            # and a flatlined car still owns its identity.
            refresh_claim()

        await _sleep(period)


async def forward_loop(car: Vehicle, forwarder: Forwarder) -> None:
    """Own the HTTP client, the POSTs and the backoff ladder. Nothing else."""
    stamp = cert_stamp()
    client = httpx.AsyncClient(**tls_kwargs())
    try:
        while not _shutdown.is_set():
            try:
                if not forwarder.buffer:
                    # Clear then re-check: add() sets the event and we are
                    # single-threaded, so there is no lost-wakeup window.
                    forwarder.ready.clear()
                    if not forwarder.buffer:
                        await _wait_for_work(forwarder)
                    continue

                # Pick up a renewed certificate before sending, not after.
                current = cert_stamp()
                if current is not None and current != stamp:
                    log.info("client certificate rotated, reconnecting")
                    await client.aclose()
                    client = httpx.AsyncClient(**tls_kwargs())
                    stamp = current

                sent = await forwarder.flush(client, car.active_dtcs())
                if sent >= settings.max_batches_per_flush and forwarder.buffer:
                    # Hit the per-flush cap with more still to go, so pace the
                    # rest. Deliberately `batch_seconds` and not
                    # `1 / sample_hz`: pacing by the batch interval is what
                    # makes the device's **request rate invariant to its
                    # backlog** --
                    #
                    #   max_batches_per_flush (1) per batch_seconds (2 s)
                    #     = 1 POST / 2 s, recovering
                    #     = 1 POST / 2 s, healthy
                    #
                    # so a recovering fleet offers exactly what a healthy one
                    # does and provisions nothing extra. Only the rows per
                    # request differ (a full 500 against ~20 steady), giving
                    # 250 rows/s/sim and a ~72 s drain for a 30-minute outage.
                    # See settings.max_batches_per_flush for the full
                    # derivation and why 4 was wrong.
                    #
                    # A 0.1 s sleep, which is what 1/sample_hz gives, adds
                    # ~0.9 s across a 40-chunk drain: a smoothing delay, not a
                    # rate limit.
                    #
                    # The `and forwarder.buffer` guard is what keeps this off
                    # the §9 latency path -- with no backlog there is nothing
                    # to pace, so steady state never sleeps here.
                    await _sleep(settings.batch_seconds)
            except Exception:
                # This loop must outlive anything a response, a DNS failure or a
                # malformed SIM_INGEST_URL can throw. httpx.InvalidURL is not an
                # httpx.HTTPError, so before this it killed the process outright.
                # asyncio.CancelledError is a BaseException and is not caught.
                log.exception("forward loop error")
                await forwarder._back_off()
    finally:
        await client.aclose()


async def run() -> None:
    vehicle_id = resolve_vehicle_id()
    # Seeded per vehicle so a given car drives the same route every run, which
    # makes "did my change break the data?" answerable.
    rng = random.Random(vehicle_id)

    car = Vehicle(vehicle_id=vehicle_id, rng=rng, fault=settings.fault)
    forwarder = Forwarder(vehicle_id)

    log.info(
        "starting",
        extra={
            "vehicle_id": vehicle_id,
            "fault": settings.fault,
            "url": settings.ingest_url,
            "mtls": bool(settings.tls_cert),
        },
    )

    sampler = asyncio.ensure_future(sample_loop(car, forwarder))
    forwarding = asyncio.ensure_future(forward_loop(car, forwarder))
    try:
        await asyncio.gather(sampler, forwarding)
    finally:
        # If either task died, the other must not keep the process alive
        # pretending the sim is healthy — and the forward loop may be parked in
        # _wait_for_work, so wake it before reaping.
        _shutdown.set()
        forwarder.ready.set()
        await asyncio.gather(sampler, forwarding, return_exceptions=True)

    log.info("stopped", extra={"vehicle_id": vehicle_id})


def main() -> None:
    start_http_server(settings.metrics_port)
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, _shutdown.set)
    loop.run_until_complete(run())


if __name__ == "__main__":
    main()
