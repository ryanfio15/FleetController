"""The HTTP contract of the only write path in the system.

Before this file there was no test of ingest's HTTP layer at all, so every
status code in TECHNICAL_PLAN §8.1 was unverified: 400/403/413/503 were
asserted only by reading the source. These cover the rows that need no broker
and no database, plus the three review findings whose whole point is a status
code (A-003 body cap, A-006 stream posture, A-008 readiness semantics).

**Driven at the ASGI layer rather than through FastAPI's TestClient.** Two
reasons, both load-bearing:

* `TestClient` needs `httpx`, which is not in `services/ingest-api/requirements
  .txt`. A test that cannot run inside the service's own image is a test that
  cannot be trusted to describe it. The driver below needs only `fastapi`,
  which is a real dependency.
* A-003's claim is "413 *without the body being read*", and "cap the
  accumulated size when Content-Length is absent". Proving either means
  counting `receive()` calls and feeding a genuinely multi-chunk body.
  `TestClient` collapses any body into a single `http.request` message and
  always derives a length, so it cannot express either case.

`pytest.importorskip` rather than a CI change: `.github/workflows/ci.yml`
installs only `./libs/fc_common` and `pytest`, and that file belongs to another
reviewer's slice. `fastapi`, `nats-py` and `prometheus-client` belong in the
same `requirements-dev.txt` `test_sim_forwarder.py` names, which is the one
lever that makes these execute in CI. Skipped rather than failed so an
`fc_common`-only environment still runs the rest of the suite.
"""

import asyncio
import json
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from conftest import import_service

pytest.importorskip("fastapi", reason="install requirements-dev.txt")
pytest.importorskip("nats", reason="install requirements-dev.txt")
prometheus_client = pytest.importorskip(
    "prometheus_client", reason="install requirements-dev.txt"
)
from nats.js.api import DiscardPolicy, StorageType  # noqa: E402

main = import_service("ingest-api", "app.main")
REGISTRY = prometheus_client.REGISTRY

# Envoy's own header for a device whose certificate CN is sim-car-0. Identity
# comes from here and never from the body (§6.1 step 3).
XFCC = 'Hash=a1b2c3;Subject="O=FleetController,OU=vehicles,CN=sim-car-0"'


# ------------------------------------------------------------- ASGI driver --


async def _call(
    path: str = "/v1/telemetry",
    method: str = "POST",
    headers: tuple = (),
    chunks: tuple = (b"",),
):
    """Invoke the app once. Returns (status, headers, body, receive_calls)."""
    scope = {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(k.lower().encode(), v.encode()) for k, v in headers],
        "client": ("127.0.0.1", 54321),
        "server": ("127.0.0.1", 8080),
    }
    pending = list(chunks)
    receive_calls = 0
    sent: list[dict] = []

    async def receive() -> dict:
        nonlocal receive_calls
        receive_calls += 1
        if pending:
            chunk = pending.pop(0)
            return {"type": "http.request", "body": chunk, "more_body": bool(pending)}
        return {"type": "http.disconnect"}

    async def send(message: dict) -> None:
        sent.append(message)

    await main.app(scope, receive, send)

    start = next(m for m in sent if m["type"] == "http.response.start")
    body = b"".join(
        m.get("body", b"") for m in sent if m["type"] == "http.response.body"
    )
    out_headers = {
        k.decode().lower(): v.decode() for k, v in start.get("headers", [])
    }
    return start["status"], out_headers, body, receive_calls


def call(**kwargs):
    return asyncio.run(_call(**kwargs))


def post(payload: bytes, *, xfcc: str | None = XFCC, **kwargs):
    """POST a body the way a real client does: with a Content-Length."""
    headers = [("content-type", "application/json"), ("content-length", str(len(payload)))]
    if xfcc is not None:
        headers.append(("x-forwarded-client-cert", xfcc))
    return call(headers=tuple(headers), chunks=(payload,), **kwargs)


def body(**overrides) -> bytes:
    payload = {
        "batch_id": "0123456789abcdef",
        "vehicle_id": "sim-car-0",
        "readings": [
            {
                "ts": datetime.now(timezone.utc).isoformat(),
                "metric": "rpm",
                "value": 1840,
            }
        ],
        "dtcs": [],
    }
    payload.update(overrides)
    return json.dumps(payload).encode()


class StubJetStream:
    """Enough JetStream to answer the publish, and to record what it saw."""

    def __init__(self, error: Exception | None = None, bytes_: int = 0, messages: int = 0):
        self.error = error
        self.published: list[tuple] = []
        self._state = SimpleNamespace(bytes=bytes_, messages=messages)

    async def publish(self, subject, payload, headers=None, timeout=None):
        if self.error is not None:
            raise self.error
        self.published.append((subject, payload, headers))
        return SimpleNamespace(stream="TELEMETRY", seq=len(self.published), duplicate=False)

    async def stream_info(self, name):
        return SimpleNamespace(config=SimpleNamespace(name=name), state=self._state)


@pytest.fixture
def js(monkeypatch):
    stub = StubJetStream()
    monkeypatch.setattr(main, "_js", stub)
    monkeypatch.setattr(main, "_nc", SimpleNamespace(is_connected=True, is_closed=False))
    return stub


def counter(status: str) -> float:
    return REGISTRY.get_sample_value("ingest_requests_total", {"status": status}) or 0.0


# -------------------------------------------------------------- happy path --


def test_a_valid_batch_is_202_and_publishes_to_the_vehicles_subject(js):
    status, _, _, receives = post(body())
    assert status == 202
    assert receives >= 1, "the driver must actually deliver the body"

    subject, payload, headers = js.published[0]
    assert subject == "TELEMETRY.sim-car-0"
    assert headers == {"Nats-Msg-Id": "0123456789abcdef"}
    # Published bytes are the raw body, not a re-serialised model: the
    # processor re-validates the same document the device signed off on.
    assert json.loads(payload)["batch_id"] == "0123456789abcdef"


# ------------------------------------------------ A-003: body size handling --


def test_oversized_content_length_is_413_before_the_body_is_read(js):
    """The core A-003 claim: rejected on the declared length, nothing awaited.

    A ~80 MB body used to be fully accumulated (twice, then again as Python
    objects) before any check ran, which OOMKills a 256Mi container.
    """
    oversized = main.settings.max_body_bytes + 1
    status, _, _, receives = call(
        headers=(
            ("content-type", "application/json"),
            ("content-length", str(oversized)),
            ("x-forwarded-client-cert", XFCC),
        ),
        chunks=(b"x" * 64,),
    )
    assert status == 413
    assert receives == 0, "the body must not be awaited at all"
    assert js.published == []


def test_a_chunked_body_over_the_cap_stops_mid_stream(js):
    """No Content-Length to trust, so the accumulated size is capped instead.

    Asserts the stream is abandoned early rather than drained: a client that
    keeps sending must not be able to make us keep buffering.
    """
    chunk = b"x" * 65536
    total = main.settings.max_body_bytes // len(chunk) + 4
    status, _, _, receives = call(
        headers=(
            ("content-type", "application/json"),
            ("transfer-encoding", "chunked"),
            ("x-forwarded-client-cert", XFCC),
        ),
        chunks=tuple([chunk] * total),
    )
    assert status == 413
    assert receives < total, "the cap must bite before the last chunk arrives"
    assert js.published == []


def test_a_body_exactly_at_the_cap_is_not_rejected_for_size(js):
    """The cap is a limit, not an off-by-one. 1 MiB exactly must pass size.

    It then fails JSON parsing, which is the point: the 413 path is not what
    rejected it.
    """
    status, _, detail, _ = call(
        headers=(
            ("content-type", "application/json"),
            ("content-length", str(main.settings.max_body_bytes)),
            ("x-forwarded-client-cert", XFCC),
        ),
        chunks=(b"x" * main.settings.max_body_bytes,),
    )
    assert status == 400
    assert b"JSON" in detail


def test_malformed_content_length_is_400_not_a_crash(js):
    status, _, _, receives = call(
        headers=(
            ("content-type", "application/json"),
            ("content-length", "not-a-number"),
            ("x-forwarded-client-cert", XFCC),
        ),
        chunks=(b"{}",),
    )
    assert status == 400
    assert receives == 0


def test_over_500_readings_is_413_not_400(js):
    """§8.1's row. The readings cap is ingest's, not the schema's."""
    now = datetime.now(timezone.utc).isoformat()
    readings = [{"ts": now, "metric": "rpm", "value": 1000} for _ in range(501)]
    status, _, _, _ = post(body(readings=readings))
    assert status == 413
    assert js.published == []


# ------------------------------------------------------- identity and 400 --


def test_body_vehicle_id_must_match_the_certificate_cn(js):
    status, _, _, _ = post(body(vehicle_id="sim-car-1"))
    assert status == 403
    assert js.published == []


def test_no_client_certificate_is_403(js):
    status, _, _, _ = post(body(), xfcc=None)
    assert status == 403
    assert js.published == []


def test_an_impossible_reading_rejects_the_whole_batch(js):
    now = datetime.now(timezone.utc).isoformat()
    status, _, _, _ = post(
        body(
            readings=[
                {"ts": now, "metric": "coolant_temp", "value": 20},
                {"ts": now, "metric": "coolant_temp", "value": 9999},
            ]
        )
    )
    assert status == 400
    assert js.published == [], "a 400 must write zero rows and publish nothing"


@pytest.mark.parametrize(
    "batch_id", ["AAAAAAAA\\r\\nNats-Rollup: all", "AAAAAAAA\\r\\nNats-Expected-Last-Sequence: 1"]
)
def test_a_header_injecting_batch_id_never_reaches_publish(js, batch_id):
    """A-001 at the HTTP boundary, not just in the model.

    The literal backslash-r-backslash-n in the parameter is a JSON escape: this
    is what a device actually puts on the wire, and `json.loads` turns it into
    real CRLF before the model ever sees it.
    """
    # Everything except batch_id is valid, so a 400 can only be the charset.
    raw = body().replace(b'"0123456789abcdef"', b'"' + batch_id.encode() + b'"')
    assert b"Nats-" in raw
    status, _, _, _ = call(
        headers=(
            ("content-type", "application/json"),
            ("content-length", str(len(raw))),
            ("x-forwarded-client-cert", XFCC),
        ),
        chunks=(raw,),
    )
    assert status == 400
    assert js.published == []


def test_a_subject_shifting_vehicle_id_never_reaches_publish(js):
    """A-002 at the HTTP boundary.

    The CN is set to the same malicious value so the identity check passes and
    the request reaches model validation — otherwise this would pass for the
    wrong reason (403, not 400).
    """
    status, _, _, _ = post(
        body(vehicle_id="a b"),
        xfcc='Hash=a1b2c3;Subject="CN=a b"',
    )
    assert status == 400
    assert js.published == []


# -------------------------------------------------- A-006: stream posture --


def test_the_stream_refuses_new_messages_rather_than_deleting_unacked_ones():
    """`discard: old` silently destroyed data no consumer had processed yet.

    It also returned a normal PubAck, so the device deleted its buffered copy,
    and `processor_consumer_pending` *fell* while loss was happening.
    """
    config = main._stream_config()
    assert config.discard is DiscardPolicy.NEW
    assert config.name == "TELEMETRY"
    assert config.subjects == ["TELEMETRY.*"]
    assert config.storage is StorageType.FILE
    # Per-subject accounting would reintroduce per-vehicle loss.
    assert not getattr(config, "discard_new_per_subject", False)


def test_the_stream_states_its_rollup_and_purge_posture():
    """A-001 belt-and-braces: never rely on the server default here.

    `Nats-Rollup: all` in a publish header purges the whole stream, and the
    only thing stopping that today is a NATS server default this code never
    asserted.
    """
    config = main._stream_config()
    assert config.allow_rollup_hdrs is False
    assert config.deny_purge is True


def test_batch_bytes_histogram_observes_accepted_bodies(js):
    """§9 specifies ingest_batch_bytes; it was not implemented at all."""
    before = REGISTRY.get_sample_value("ingest_batch_bytes_count") or 0.0
    payload = body()
    status, _, _, _ = post(payload)
    assert status == 202

    after = REGISTRY.get_sample_value("ingest_batch_bytes_count")
    assert after == before + 1
    total = REGISTRY.get_sample_value("ingest_batch_bytes_sum")
    assert total is not None and total >= len(payload)


def test_stream_gauges_come_from_stream_info():
    """The only answer to "how close to max_bytes are we".

    Nothing polled stream_info() before, which is why the P-2 eviction was
    unobservable rather than merely under-instrumented.
    """
    asyncio.run(main._refresh_stream_gauges(StubJetStream(bytes_=4096, messages=17)))
    labels = {"stream": main.settings.stream_name}
    assert REGISTRY.get_sample_value("jetstream_stream_bytes", labels) == 4096
    assert REGISTRY.get_sample_value("jetstream_stream_messages", labels) == 17


# ------------------------------- A-101 (A2/F2): the dead-letter stream --


def test_the_dlq_stream_is_declared():
    """§6.2 specifies "-> DLQ subject TELEMETRY_DLQ after max_deliver".

    Nothing created it, so the processor's only option on a poison batch was to
    nak until max_deliver dropped it silently. Declared here because this is
    where stream topology lives; the processor is the producer.
    """
    config = main._dlq_stream_config()
    assert config.name == "TELEMETRY_DLQ"
    assert config.subjects == ["TELEMETRY_DLQ"]
    # Must not overlap the main stream's filter, or the two capture each
    # other's messages.
    assert config.subjects[0] not in main._stream_config().subjects
    # A full DLQ must never fail the publish that gets a poison batch out of
    # the consumer's way -- see the docstring in app/main.py.
    assert config.discard is DiscardPolicy.OLD
    assert config.max_bytes < main._stream_config().max_bytes


# --------------------------------- A-008: readiness and the 503 contract --


def test_readyz_is_ok_while_nats_is_down(monkeypatch):
    """Readiness is deliberately decoupled from NATS.

    ingest is a NodePort Service: failing readiness empties the endpoint list
    and kube-proxy *rejects* the connection, so the device gets a TCP reset
    instead of the 503 + Retry-After the contract promises, and the 503 counter
    never increments. The 503 belongs in the response, not the endpoint list.
    """
    monkeypatch.setattr(main, "_js", None)
    monkeypatch.setattr(main, "_nc", None)
    status, _, payload, _ = call(path="/readyz", method="GET")
    assert status == 200
    assert json.loads(payload) == {"status": "ok"}


def test_healthz_never_touches_nats(monkeypatch):
    monkeypatch.setattr(main, "_js", None)
    monkeypatch.setattr(main, "_nc", None)
    status, _, _, _ = call(path="/healthz", method="GET")
    assert status == 200


def test_telemetry_is_503_with_retry_after_while_nats_is_down(monkeypatch):
    monkeypatch.setattr(main, "_js", None)
    monkeypatch.setattr(main, "_nc", None)
    before = counter("503")
    status, headers, _, _ = post(body())
    assert status == 503
    assert headers["retry-after"] == str(main.settings.retry_after_seconds)
    # The counter is the whole point: a TCP reset increments nothing.
    assert counter("503") == before + 1


def test_a_failing_publish_is_503_with_retry_after(monkeypatch):
    stub = StubJetStream(error=TimeoutError("no PubAck"))
    monkeypatch.setattr(main, "_js", stub)
    status, headers, _, _ = post(body())
    assert status == 503
    assert headers["retry-after"] == "5"


def test_the_maintainer_replaces_a_closed_connection(monkeypatch):
    """nats-py recovers a *disconnected* client; a *closed* one never returns.

    Without this the background task would poll a dead handle forever while
    every request answered 503 — the old CrashLoopBackOff traded for a quieter,
    longer outage that no probe reports.
    """
    state = {"closed": False}

    async def close():
        state["closed"] = True

    dead = SimpleNamespace(is_connected=False, is_closed=True, close=close)
    monkeypatch.setattr(main, "_nc", dead)
    monkeypatch.setattr(main, "_js", StubJetStream())
    monkeypatch.setattr(main.settings, "nats_poll_seconds", 0.01)

    attempts = []

    async def reconnect():
        attempts.append(1)
        raise ConnectionRefusedError("still down")

    monkeypatch.setattr(main, "_connect_jetstream", reconnect)

    async def run():
        task = asyncio.create_task(main._maintain_jetstream())
        await asyncio.sleep(0.05)
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass

    asyncio.run(run())
    assert state["closed"], "the dead client must be dropped, not polled forever"
    assert attempts, "and a fresh connect attempted"
    assert main._js is None


class StubConnection:
    """A nats.NATS stand-in for the shutdown paths."""

    def __init__(self, *, is_connected: bool, drain_error: Exception | None = None):
        self.is_connected = is_connected
        self.is_closed = False
        self.drain_error = drain_error
        self.drained = 0
        self.closed = 0

    async def drain(self):
        self.drained += 1
        if self.drain_error is not None:
            raise self.drain_error

    async def close(self):
        self.closed += 1


def run_lifespan(monkeypatch, nc):
    """Enter and leave the lifespan, so the shutdown branch actually runs."""
    monkeypatch.setattr(main, "_nc", nc)
    # Non-None so the maintainer skips its connect branch and cannot clear the
    # globals out from under the assertions; long poll so it just sleeps.
    monkeypatch.setattr(main, "_js", StubJetStream())
    monkeypatch.setattr(main.settings, "nats_poll_seconds", 30.0)

    async def scenario():
        async with main.lifespan(main.app):
            await asyncio.sleep(0)

    asyncio.run(scenario())


def test_shutdown_does_not_drain_a_connection_that_is_not_connected(monkeypatch):
    """nats-py's drain() raises unless the client is actually connected.

    It rejects a closed client *and* a merely reconnecting one, which is the
    common case: a rollout overlapping a NATS blip. Before A-008 the app could
    not finish startup without a live connection, so an unguarded drain was
    safe; now it can shut down having never connected, and an unguarded drain
    turns a clean SIGTERM into a non-zero exit on every such rollout.
    """
    nc = StubConnection(
        is_connected=False, drain_error=RuntimeError("nats: connection closed")
    )
    run_lifespan(monkeypatch, nc)

    assert nc.drained == 0, "drain must not be attempted on a dead connection"
    assert nc.closed == 1, "it must be closed instead, so the socket is released"
    assert main._nc is None


def test_shutdown_survives_a_drain_that_raises_anyway(monkeypatch):
    """Belt and braces: connected at the check, broken by the time we drain."""
    nc = StubConnection(is_connected=True, drain_error=RuntimeError("mid-drain"))
    run_lifespan(monkeypatch, nc)
    assert nc.drained == 1


# --------------------------------- A-008/2: bound the outage log volume --


def test_nats_problem_logging_is_rate_limited_and_still_counted(monkeypatch):
    """One line a minute instead of one traceback a second.

    nats-py's default error_cb emits a full traceback per reconnect attempt;
    at reconnect_time_wait=1 that was measured at 12 ERROR records in 12 s,
    ~130 MB/day/replica. A-008 removed the bound that used to exist (the pod
    restarting), so the volume became unbounded in duration.
    """
    lines = []
    monkeypatch.setattr(
        main,
        "log",
        SimpleNamespace(
            warning=lambda msg, **kw: lines.append((msg, kw)),
            info=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
        ),
    )
    monkeypatch.setattr(main, "_nats_problem_logged_at", 0.0)
    monkeypatch.setattr(main, "_nats_problems_suppressed", 0)
    monkeypatch.setattr(main.settings, "nats_error_log_seconds", 60.0)

    before = REGISTRY.get_sample_value("ingest_nats_errors_total") or 0.0
    for _ in range(12):
        main._log_nats_problem("nats error", ConnectionRefusedError("refused"))

    assert len(lines) == 1, "12 failures inside one interval must be one line"
    assert lines[0][1]["exc_info"] is not None, "the first keeps its traceback"
    assert (
        REGISTRY.get_sample_value("ingest_nats_errors_total") == before + 12
    ), "a suppressed line must still increment the counter"

    # When the interval expires the next line says how many it stands for, so
    # suppression loses no information.
    monkeypatch.setattr(main, "_nats_problem_logged_at", time.monotonic() - 61.0)
    main._log_nats_problem("nats error", ConnectionRefusedError("again"))
    assert len(lines) == 2
    assert lines[1][1]["extra"]["suppressed"] == 11
    assert lines[1][1]["exc_info"] is None, "only the first carries a traceback"


def test_the_nats_client_is_given_our_error_callback(monkeypatch):
    """Without this wiring the rate limiter is dead code and nats-py spams."""
    captured = {}

    async def fake_connect(url, **kwargs):
        captured.update(kwargs)
        raise ConnectionRefusedError("not connecting in a unit test")

    monkeypatch.setattr(main.nats, "connect", fake_connect)
    with pytest.raises(ConnectionRefusedError):
        asyncio.run(main._connect_jetstream())

    assert captured["error_cb"] is main._on_nats_error
    assert captured["max_reconnect_attempts"] == -1


# ------------------------------- A-012/1: the 202 path is attributable --


def test_an_accepted_batch_is_logged_with_its_ids(js, monkeypatch):
    """The success path was the only outcome with no attributable line.

    Envoy's access log cannot carry batch_id (it never sees the body) and
    uvicorn's carries neither id with a peer that is always the sidecar, so
    §9's "vehicle_id and batch_id on every line" failed on the one outcome
    that happens in normal operation.
    """
    lines = []
    monkeypatch.setattr(
        main,
        "log",
        SimpleNamespace(
            info=lambda msg, **kw: lines.append((msg, kw)),
            warning=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
        ),
    )

    status, _, _, _ = post(body())
    assert status == 202

    accepted = [kw["extra"] for msg, kw in lines if msg == "batch accepted"]
    assert len(accepted) == 1
    entry = accepted[0]
    assert entry["batch_id"] == "0123456789abcdef"
    assert entry["vehicle_id"] == "sim-car-0"
    assert entry["subject"] == "TELEMETRY.sim-car-0"
    assert entry["readings"] == 1
    # A-013: an mTLS-verified 202 was indistinguishable from one accepted
    # through the Stage 0 insecure fallback.
    assert entry["verified"] is True


def test_enabling_insecure_identity_warns_at_startup(monkeypatch):
    """A-013: `verified` on the accept path cannot answer "is the flag armed".

    If every device happens to present a valid certificate the insecure branch
    is never taken and every line reads verified: true — indistinguishable
    from the flag being off. This warning is the only signal that the most
    security-relevant setting in the service is enabled.
    """
    lines = []
    monkeypatch.setattr(
        main,
        "log",
        SimpleNamespace(
            warning=lambda msg, **kw: lines.append(msg),
            info=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
        ),
    )
    monkeypatch.setattr(main.settings, "allow_insecure_identity", True)
    run_lifespan(monkeypatch, StubConnection(is_connected=False))

    assert any("insecure identity is ENABLED" in msg for msg in lines)


def test_the_default_startup_is_silent_about_identity(monkeypatch):
    """The warning has to mean something, so it must not fire when off."""
    lines = []
    monkeypatch.setattr(
        main,
        "log",
        SimpleNamespace(
            warning=lambda msg, **kw: lines.append(msg),
            info=lambda *a, **kw: None,
            error=lambda *a, **kw: None,
        ),
    )
    assert main.settings.allow_insecure_identity is False
    run_lifespan(monkeypatch, StubConnection(is_connected=False))

    assert not any("insecure identity" in msg for msg in lines)


def test_the_app_serves_before_nats_is_reachable(monkeypatch):
    """The A-008 regression, encoded.

    `lifespan` used to await the connect, and with max_reconnect_attempts=-1
    nats-py retries forever rather than raising, so with NATS down at pod start
    uvicorn never bound and the liveness probe CrashLoopBackOff'd a pod whose
    only problem was a dependency. Startup must now complete regardless, the
    probes must answer, and telemetry must get the contracted 503.
    """
    attempts = 0

    async def refuse():
        nonlocal attempts
        attempts += 1
        raise ConnectionRefusedError("nats is not up")

    monkeypatch.setattr(main, "_connect_jetstream", refuse)
    monkeypatch.setattr(main.settings, "nats_poll_seconds", 0.01)
    monkeypatch.setattr(main, "_js", None)
    monkeypatch.setattr(main, "_nc", None)

    async def scenario():
        async with main.lifespan(main.app):
            # Startup has returned. Give the maintainer time to fail at least
            # once, then prove the app is answering anyway.
            await asyncio.sleep(0.05)
            health = await _call(path="/healthz", method="GET")
            ready = await _call(path="/readyz", method="GET")
            payload = body()
            telemetry = await _call(
                headers=(
                    ("content-type", "application/json"),
                    ("content-length", str(len(payload))),
                    ("x-forwarded-client-cert", XFCC),
                ),
                chunks=(payload,),
            )
            return health, ready, telemetry

    health, ready, telemetry = asyncio.run(scenario())

    assert attempts >= 1, "the maintainer must keep retrying in the background"
    assert health[0] == 200
    assert ready[0] == 200
    assert telemetry[0] == 503
    assert telemetry[1]["retry-after"] == "5"
    # Readiness no longer carries this signal, so the gauge has to.
    assert REGISTRY.get_sample_value("ingest_nats_connected") == 0.0
