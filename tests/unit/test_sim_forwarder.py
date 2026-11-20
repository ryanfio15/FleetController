"""The store-and-forward contract, which is where the sim's data loss lives.

`Forwarder` decides, for every HTTP status ingest can return, whether 500
readings are kept or thrown away. Nothing else in the repo exercised it: the
module that *uses* the tested `identity.py` was itself untested and unimported,
so a 400-vs-503 confusion, a reversed re-queue or an exception escaping the
loop all shipped green.

These need no containers and no network — `httpx.MockTransport` answers the
POSTs — but they do need `httpx` and `prometheus_client`, which the test
environment installs only via `requirements-dev.txt`. Skipped, not failed, when
they are absent, so a `fc_common`-only environment still runs the rest.
"""

import asyncio

import pytest

httpx = pytest.importorskip("httpx", reason="install requirements-dev.txt")
prometheus_client = pytest.importorskip(
    "prometheus_client", reason="install requirements-dev.txt"
)

from conftest import import_service  # noqa: E402

sim_main = import_service("vehicle-sim", "app.main")
settings = sim_main.settings
REGISTRY = prometheus_client.REGISTRY


# ----------------------------------------------------------------- harness --


@pytest.fixture(autouse=True)
def clean_shutdown_flag():
    """`_shutdown` is module state; a test that sets it must not leak it."""
    sim_main._shutdown.clear()
    yield
    sim_main._shutdown.clear()


@pytest.fixture(autouse=True)
def small_buffers(monkeypatch):
    monkeypatch.setattr(settings, "max_readings_per_batch", 2)
    monkeypatch.setattr(settings, "buffer_max_readings", 100)
    # Deliberately above the shipped default of 1. Most tests here are about
    # drain, re-queue and drop semantics, which need a flush that can send more
    # than one chunk; the default's calibration is asserted separately so this
    # override cannot quietly become the thing under test.
    monkeypatch.setattr(settings, "max_batches_per_flush", 4)
    monkeypatch.setattr(settings, "retry_base_seconds", 1.0)
    monkeypatch.setattr(settings, "retry_max_seconds", 30.0)
    monkeypatch.setattr(settings, "ingest_url", "http://ingest:8080/v1/telemetry")


@pytest.fixture
def slept(monkeypatch):
    """Record every backoff instead of serving it.

    Also what makes the Retry-After assertions possible: the number the sim
    decided to wait is the observable, not the wall clock.
    """
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(sim_main, "_sleep", fake_sleep)
    return waits


class Ingest:
    """A scripted ingest. Each entry is a status, or a callable, or an exception."""

    def __init__(self, *script):
        self.script = list(script)
        self.bodies: list[dict] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        import json

        self.bodies.append(json.loads(request.content))
        step = self.script.pop(0) if self.script else 202
        if isinstance(step, BaseException):
            raise step
        if callable(step):
            return step(request)
        return httpx.Response(step, text="")

    @property
    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))

    @property
    def batch_ids(self) -> list[str]:
        return [b["batch_id"] for b in self.bodies]


def readings(n: int, start: int = 0) -> list[dict]:
    return [
        {"ts": f"2026-01-01T00:00:{i:02d}+00:00", "metric": "speed", "value": float(i)}
        for i in range(start, start + n)
    ]


def values(buffer) -> list[float]:
    return [r["value"] for r in buffer]


def counter(name: str, **labels) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


def flush(forwarder, ingest, dtcs=()) -> int:
    async def go():
        async with ingest.client as client:
            return await forwarder.flush(client, list(dtcs))

    return asyncio.run(go())


# -------------------------------------------------------- Retry-After parse --


@pytest.mark.parametrize(
    "header, expected",
    [
        (None, None),
        ("7", 7.0),
        ("0", 0.0),
        ("2.5", 2.5),
        # RFC 7231 allows an HTTP-date. float() raises ValueError on it, and
        # that exception used to propagate out of run() and kill the process —
        # with no Compose restart policy, that car was gone for the rest of the
        # run and nothing said so (A-310).
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("", None),
        ("-5", None),
        ("nan", None),
        ("later", None),
    ],
)
def test_retry_after_is_parsed_defensively(header, expected):
    headers = {} if header is None else {"Retry-After": header}
    response = httpx.Response(503, headers=headers)
    assert sim_main.retry_after_seconds(response) == expected


# ----------------------------------------------------------------- the 202 --


def test_202_drains_the_buffer_and_resets_the_backoff(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.backoff = 16.0
    forwarder.add(readings(4))

    ingest = Ingest(202, 202)
    assert flush(forwarder, ingest) == 2

    assert list(forwarder.buffer) == []
    assert forwarder.backoff == settings.retry_base_seconds
    assert slept == []
    # Contract shape, since nothing else asserts it on the device side.
    assert ingest.bodies[0]["vehicle_id"] == "sim-car-0"
    assert len(ingest.bodies[0]["readings"]) == 2


def test_batches_go_oldest_first():
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(4))

    ingest = Ingest(202, 202)
    flush(forwarder, ingest)

    sent = [r["value"] for body in ingest.bodies for r in body["readings"]]
    assert sent == [0.0, 1.0, 2.0, 3.0]


# ------------------------------------------------------- retryable statuses --


@pytest.mark.parametrize("status", [429, 500, 502, 503, 504])
def test_a_retryable_status_requeues_the_chunk_in_original_order(status, slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(4))

    # `extendleft(reversed(chunk))` is the only arrangement that restores the
    # original order; `extendleft(chunk)` silently reverses it, and out-of-order
    # readings are invisible until a trip's distance comes out negative.
    assert flush(forwarder, Ingest(status)) == 1
    assert values(forwarder.buffer) == [0.0, 1.0, 2.0, 3.0]
    assert len(slept) == 1


def test_order_survives_many_consecutive_retries(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(6))

    for _ in range(5):
        flush(forwarder, Ingest(503))

    assert values(forwarder.buffer) == [0.0, 1.0, 2.0, 3.0, 4.0, 5.0]


def test_a_retryable_status_stops_the_flush_rather_than_hammering(slept):
    """One POST, not one per buffered chunk: ingest said it is overloaded."""
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(8))

    ingest = Ingest(503, 202, 202, 202)
    assert flush(forwarder, ingest) == 1
    assert len(ingest.bodies) == 1


def test_retry_after_is_honoured(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))

    def overloaded(request):
        return httpx.Response(503, headers={"Retry-After": "7"})

    flush(forwarder, Ingest(overloaded))
    assert slept == [7.0]


def test_retry_after_is_clamped_to_retry_max_seconds(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))

    def go_away_for_an_hour(request):
        return httpx.Response(503, headers={"Retry-After": "3600"})

    flush(forwarder, Ingest(go_away_for_an_hour))
    assert slept == [settings.retry_max_seconds]


def test_an_http_date_retry_after_requeues_and_the_loop_survives(slept):
    """The A-310 regression guard, in the shape the finding specifies."""
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))

    def dated(request):
        return httpx.Response(
            503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"}
        )

    assert flush(forwarder, Ingest(dated)) == 1
    assert values(forwarder.buffer) == [0.0, 1.0]
    # Fell back to the local ladder rather than raising.
    assert len(slept) == 1
    assert settings.retry_base_seconds <= slept[0] <= settings.retry_max_seconds


def test_a_connection_error_requeues_and_backs_off(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(4))

    ingest = Ingest(httpx.ConnectError("no route to host"))
    assert flush(forwarder, ingest) == 0

    assert values(forwarder.buffer) == [0.0, 1.0, 2.0, 3.0]
    assert len(slept) == 1


# ------------------------------------------------------- terminal statuses --


@pytest.mark.parametrize("status", [400, 403, 413])
def test_a_rejected_batch_is_dropped_and_counted(status, slept):
    """Plan §6.5: retrying a malformed batch forever is a poison-pill livelock.

    The chunk is gone on purpose — but it must be *counted* gone, because the
    counter is the only thing distinguishing a healthy sim from one discarding
    100% of its readings (A-338).
    """
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))

    before = counter("sim_readings_dropped_total", reason=f"http_{status}")
    assert flush(forwarder, Ingest(status)) == 1

    assert list(forwarder.buffer) == []
    assert counter("sim_readings_dropped_total", reason=f"http_{status}") == before + 2
    # Not a reason to back off: the next batch may well be fine.
    assert slept == []


def test_a_rejected_batch_does_not_stall_the_ones_behind_it(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(4))

    ingest = Ingest(400, 202)
    assert flush(forwarder, ingest) == 2
    assert list(forwarder.buffer) == []
    assert values(ingest.bodies[1]["readings"]) == [2.0, 3.0]


# --------------------------------------------------------- the batch_id (A-005)


def test_a_retried_chunk_keeps_its_batch_id(slept):
    """ingest publishes with `Nats-Msg-Id: batch_id` (plan §6.2).

    Re-rolling uuid4() on every attempt made that dedup window inert: the same
    500 readings re-sent after a 503 arrived with a new identity and
    deduplicated against nothing, so one 503 became a duplicate batch in
    JetStream.
    """
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))

    ingest = Ingest(503)
    flush(forwarder, ingest)
    flush(forwarder, ingest)  # same chunk, second attempt

    assert len(ingest.batch_ids) == 2
    assert ingest.batch_ids[0] == ingest.batch_ids[1]


def test_each_new_chunk_gets_its_own_batch_id():
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(4))

    ingest = Ingest(202, 202)
    flush(forwarder, ingest)

    assert ingest.batch_ids[0] != ingest.batch_ids[1]


def test_a_batch_id_is_not_reused_after_a_202(slept):
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))
    ingest = Ingest(202)
    flush(forwarder, ingest)

    forwarder.add(readings(2, start=10))
    flush(forwarder, ingest)

    assert ingest.batch_ids[0] != ingest.batch_ids[1]


def test_eviction_forgets_the_held_batch_id(slept):
    """Overflow takes readings off the *left* — where a re-queued chunk sits.

    Keeping the batch_id would then describe content that no longer exists, and
    the dedup header would suppress a batch that was never actually stored.
    """
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(2))
    flush(forwarder, Ingest(503))
    assert forwarder._retry is not None

    forwarder.buffer = type(forwarder.buffer)(forwarder.buffer, maxlen=2)
    forwarder.add(readings(2, start=50))
    assert forwarder._retry is None


# ------------------------------------------------------------- the overflow --


def test_overflow_evicts_the_oldest_and_counts_it():
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.buffer = type(forwarder.buffer)(maxlen=5)

    forwarder.add(readings(4))
    before = counter("sim_readings_dropped_total", reason="buffer_full")
    forwarder.add(readings(4, start=4))

    # The *oldest* go: a store-and-forward buffer that dropped the newest would
    # backfill a window it had already covered and lose the live edge.
    assert values(forwarder.buffer) == [3.0, 4.0, 5.0, 6.0, 7.0]
    assert counter("sim_readings_dropped_total", reason="buffer_full") == before + 3


def test_a_buffer_with_room_drops_nothing():
    forwarder = sim_main.Forwarder("sim-car-0")
    before = counter("sim_readings_dropped_total", reason="buffer_full")
    forwarder.add(readings(10))
    assert counter("sim_readings_dropped_total", reason="buffer_full") == before


# --------------------------------------------------- the paced drain (A-311) --


def test_flush_stops_at_the_per_flush_cap(slept, monkeypatch):
    """The cap *mechanism*, exercised at an explicit value.

    Deliberately not the shipped default: this asserts that `flush` honours
    whatever the cap is and leaves the remainder buffered in order. The default
    is a separate, calibrated question — see the test below.

    Without any cap the first 202 after an outage reset the backoff and fired up
    to 40 back-to-back 500-reading POSTs per sim; 50 sims x 20,000 buffered
    readings is a million readings hurled at a just-recovered ingest.
    """
    monkeypatch.setattr(settings, "max_batches_per_flush", 4)

    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(40))

    assert flush(forwarder, Ingest()) == 4
    # 4 chunks x 2 readings sent, the rest still held and still in order.
    assert values(forwarder.buffer)[0] == 8.0
    assert len(forwarder.buffer) == 32


def test_the_default_cap_keeps_the_request_rate_invariant_to_the_backlog():
    """The calibration, which is a different claim from the mechanism.

    B2's ruling: a device's request rate should be invariant to its backlog. At
    a cap of 1 the sim offers one POST per `batch_seconds` whether it is healthy
    or draining 20,000 readings, so recovery provisions nothing that steady
    state does not already provision.

    At 4 the peak offered rate was 50,000 rows/s across 50 sims — to the row,
    B2's **5,000-vehicle** write load, presented by a 50-vehicle deployment on
    every recovery. It was not absorbed either: per-replica backfill capacity is
    ~40 msg/s against 100 offered, and KEDA needs 1-2 minutes to reach 6
    replicas while the drain lasts 20 seconds. The stampede was not absorbed,
    only moved from the device into the broker.

    Pinned as a test because 4 was an uncalibrated constant that read as
    deliberate, and the next person to "tune" this needs the derivation to fail
    against rather than a comment to skim.
    """
    fresh = type(settings)()
    assert fresh.max_batches_per_flush == 1

    # One POST per batch interval, recovering and healthy alike.
    assert fresh.max_batches_per_flush / fresh.batch_seconds == 0.5

    # 1 x 500 / 2 s = 250 rows/s/sim; 12,500 across 50 sims, which one
    # processor replica absorbs with headroom.
    rows_per_second = (
        fresh.max_batches_per_flush * fresh.max_readings_per_batch
    ) / fresh.batch_seconds
    assert rows_per_second == 250.0
    assert rows_per_second * 50 == 12_500.0

    # A full buffer drains in ~80 s of pacing (B2 measures ~83 s including
    # flush overhead); a real 30-minute outage buffers ~18,000 and takes ~72 s.
    chunks = fresh.buffer_max_readings / fresh.max_readings_per_batch
    assert chunks * fresh.batch_seconds == 80.0


def test_the_backfill_is_paced_by_the_batch_interval(monkeypatch):
    """One flush per batch interval, at the shipped cap.

    `max_batches_per_flush` per `batch_seconds` is the recovery rate, and at the
    default cap of 1 that is one POST per 2 s — the same rate a healthy sim
    offers, which is the point (see the calibration test above). Pacing by
    `1 / sample_hz` instead gave 0.1 s per flush: about 0.9 s spread across a
    40-chunk drain, a smoothing delay rather than a rate limit.
    """
    monkeypatch.setattr(settings, "batch_seconds", 2.0)
    # Deliberately different from batch_seconds, so a regression to
    # `1 / sample_hz` (0.1) is visible rather than coincidentally equal.
    monkeypatch.setattr(settings, "sample_hz", 10.0)
    # The shipped cap, not the fixture's override: this is about what the
    # running sim does.
    monkeypatch.setattr(settings, "max_batches_per_flush", 1)

    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.add(readings(40))  # 20 chunks of 2, one per paced flush

    ingest = Ingest()  # 202 for everything
    waits: list[float] = []

    async def fake_sleep(seconds):
        waits.append(seconds)
        if len(waits) >= 2:
            sim_main._shutdown.set()

    monkeypatch.setattr(sim_main, "_sleep", fake_sleep)
    # Built before the patch: `sim_main.httpx` *is* the httpx module, so
    # patching AsyncClient on it would also hijack Ingest.client's own
    # construction and recurse.
    stub_client = ingest.client
    monkeypatch.setattr(sim_main.httpx, "AsyncClient", lambda **kw: stub_client)

    import random

    car = sim_main.Vehicle(
        vehicle_id="sim-car-0", rng=random.Random("sim-car-0"), fault="none"
    )
    asyncio.run(sim_main.forward_loop(car, forwarder))

    assert waits, "the cap was hit with data left, so it must have paced"
    assert all(w == 2.0 for w in waits), waits
    # No backoff happened, so every recorded sleep is the pacing one.
    assert forwarder.backoff == settings.retry_base_seconds


def test_backoff_jitter_spans_the_whole_ladder(slept):
    """Decorrelated jitter, not +-20% of wherever the ladder happens to be.

    +-20% meant 50 sims pinned at the 30 s ceiling re-converged into a
    12-second window and retried together.
    """
    forwarder = sim_main.Forwarder("sim-car-0")
    forwarder.backoff = settings.retry_max_seconds

    async def go():
        for _ in range(60):
            await forwarder._back_off()

    asyncio.run(go())

    assert all(
        settings.retry_base_seconds <= w <= settings.retry_max_seconds for w in slept
    )
    # A 60-draw sample of uniform(1, 30) landing entirely in the top two thirds
    # has probability ~1e-10; this is the assertion +-20% jitter fails.
    assert min(slept) < settings.retry_max_seconds / 3


def test_the_backoff_ladder_doubles_and_is_capped(slept):
    forwarder = sim_main.Forwarder("sim-car-0")

    async def go():
        seen = [forwarder.backoff]
        for _ in range(10):
            await forwarder._back_off()
            seen.append(forwarder.backoff)
        return seen

    ladder = asyncio.run(go())
    assert ladder[:6] == [1.0, 2.0, 4.0, 8.0, 16.0, 30.0]
    assert ladder[-1] == settings.retry_max_seconds


# -------------------------------------------------- sampling is independent --


def _run_sample_loop(car, forwarder, stop_after, monkeypatch, deltas=None):
    """Drive sample_loop for a fixed number of ticks, with no forward loop.

    When `deltas` is given, the monotonic clock advances by that many seconds
    per tick instead of by real time, so "the model follows the wall clock" is
    an assertion rather than a stopwatch. The clock is a *value* the fake sleep
    moves, never a consumed iterator: asyncio reads time.monotonic() too, and
    an iterator would hand the event loop our test data.
    """
    state = {"n": 0, "now": 1000.0}

    async def fake_sleep(seconds):
        state["n"] += 1
        if deltas:
            i = state["n"] - 1
            state["now"] += deltas[i] if i < len(deltas) else deltas[-1]
        if state["n"] >= stop_after:
            sim_main._shutdown.set()

    monkeypatch.setattr(sim_main, "_sleep", fake_sleep)

    real_monotonic = sim_main.time.monotonic
    loop = asyncio.new_event_loop()
    try:
        if deltas:
            # Restored before the loop is closed: a frozen clock is fine for
            # sample_loop, which only ever reads it, but not for asyncio's own
            # shutdown bookkeeping.
            sim_main.time.monotonic = lambda: state["now"]
        loop.run_until_complete(sim_main.sample_loop(car, forwarder))
    finally:
        sim_main.time.monotonic = real_monotonic
        loop.close()
    return state["n"]


def test_sampling_does_not_depend_on_forwarding(monkeypatch):
    """A-305. The sim must generate a timeline it can later backfill.

    Sampling and forwarding used to share a coroutine, so the backoff ladder
    (up to 36 s a step) and the POST timeout blocked generation: a 60 s outage
    spent ~61 s asleep against ~12 s sampling, and ~80% of the readings in the
    "gap" were never created. A buffer can only replay a timeline that exists.
    """
    monkeypatch.setattr(settings, "sample_hz", 1.0)
    monkeypatch.setattr(settings, "batch_seconds", 2.0)
    monkeypatch.setattr(settings, "fault", "none")

    import random

    car = sim_main.Vehicle(
        vehicle_id="sim-car-0", rng=random.Random("sim-car-0"), fault="none"
    )
    forwarder = sim_main.Forwarder("sim-car-0")

    _run_sample_loop(car, forwarder, stop_after=6, monkeypatch=monkeypatch)

    # No client was ever constructed, no POST was ever made, and readings piled
    # up anyway: 6 samples x 10 metrics, handed over at each 2-sample boundary.
    assert len(forwarder.buffer) == 60
    assert forwarder.ready.is_set()


def test_the_model_advances_by_measured_wall_clock(monkeypatch):
    """The other half of A-305: `car.step(period)` made the car teleport.

    Model time advanced one nominal period per *iteration* regardless of real
    time, so after a stall the drive cycle desynchronised from the
    datetime.now() timestamps the readings carry.
    """
    monkeypatch.setattr(settings, "sample_hz", 1.0)
    monkeypatch.setattr(settings, "batch_seconds", 1.0)
    monkeypatch.setattr(settings, "fault", "none")

    import random

    car = sim_main.Vehicle(
        vehicle_id="sim-car-0", rng=random.Random("sim-car-0"), fault="none"
    )
    # A clock that stalls 3 s between the second and third sample.
    _run_sample_loop(
        car, sim_main.Forwarder("sim-car-0"), 3, monkeypatch, deltas=[1.0, 3.0]
    )

    # 1 + 1 + 3 = 5 s of model time over three samples, not 3 x period.
    assert car.elapsed == pytest.approx(5.0)


def test_a_suspended_process_does_not_teleport_the_car(monkeypatch):
    """A laptop resuming from sleep is not a car doing 400 km/h."""
    monkeypatch.setattr(settings, "sample_hz", 1.0)
    monkeypatch.setattr(settings, "batch_seconds", 1.0)
    monkeypatch.setattr(settings, "fault", "none")

    import random

    car = sim_main.Vehicle(
        vehicle_id="sim-car-0", rng=random.Random("sim-car-0"), fault="none"
    )
    # An hour passes between the first and second sample.
    _run_sample_loop(
        car, sim_main.Forwarder("sim-car-0"), 2, monkeypatch, deltas=[3600.0]
    )

    assert car.elapsed <= 1.0 + sim_main.MAX_STEP_SECONDS


def test_the_lease_is_renewed_even_when_the_car_reports_nothing(monkeypatch):
    """A-327 + A-303. Under the flatline fault sample() returns {} forever.

    The renewal has to sit outside `if pending:` or a flatlined car quietly
    loses its identity to a reaper while still running.
    """
    monkeypatch.setattr(settings, "sample_hz", 1.0)
    monkeypatch.setattr(settings, "batch_seconds", 1.0)
    monkeypatch.setattr(settings, "fault", "flatline")
    monkeypatch.setattr(settings, "fault_after_seconds", 0.0)

    renewals = []
    monkeypatch.setattr(sim_main, "refresh_claim", lambda: renewals.append(1))

    import random

    car = sim_main.Vehicle(
        vehicle_id="sim-car-0", rng=random.Random("sim-car-0"), fault="flatline"
    )
    forwarder = sim_main.Forwarder("sim-car-0")
    _run_sample_loop(car, forwarder, stop_after=4, monkeypatch=monkeypatch)

    assert list(forwarder.buffer) == []
    assert len(renewals) == 4
