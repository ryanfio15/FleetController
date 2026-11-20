"""Importing stream-processor modules in a test environment that has no driver.

CI installs `./libs/fc_common` and `pytest` and nothing else
(`.github/workflows/ci.yml`), which is what keeps the unit suite fast and
hermetic. `stream-processor/app/main.py` and `app/rollup.py` nevertheless
import `nats`, `prometheus_client` and `psycopg_pool` at module scope.

The parts of those two modules that decide whether telemetry survives — the
A-101 error classifier and the SQL in `rollup.STATEMENTS` — need none of that
at runtime, so rather than leaving the service's most consequential logic
untested, this installs minimal stand-ins for the duration of the import and
removes them again. The imported module keeps its references, so the stubs stay
alive for the test; nothing else in the session sees them. That matters: both
ingest-api and vehicle-sim import the real `nats`, and a leaked fake would
silently change their tests.

Not named `test_*`, so pytest does not collect it.

The metric stubs record every increment, which is how test_processor_ack.py
asserts on `processor_dlq_total` and `processor_alerts_opened_total` without a
Prometheus registry.
"""

import contextlib
import sys
from types import ModuleType

from conftest import import_service


class FakeMetric:
    """A Counter/Gauge/Histogram that remembers what was done to it."""

    def __init__(self, name="", documentation="", labelnames=(), **kwargs):
        self.name = name
        self.labelnames = tuple(labelnames)
        self.calls: list[tuple[tuple, float]] = []

    # --- unlabelled use
    def inc(self, amount: float = 1) -> None:
        self.calls.append(((), amount))

    def set(self, value: float) -> None:
        self.calls.append(((), value))

    @contextlib.contextmanager
    def time(self):
        yield

    # --- labelled use
    def labels(self, *args, **kwargs):
        key = tuple(kwargs.items()) if kwargs else tuple(args)
        return _LabelledMetric(self, key)

    # --- assertions
    def total(self, **labels) -> float:
        """Summed increments for one label set, or for everything if none given."""
        key = tuple(labels.items())
        return sum(a for k, a in self.calls if not labels or k == key)

    def label_values(self) -> list[tuple]:
        return [k for k, _ in self.calls]


class _LabelledMetric:
    def __init__(self, parent: FakeMetric, key: tuple):
        self._parent, self._key = parent, key

    def inc(self, amount: float = 1) -> None:
        self._parent.calls.append((self._key, amount))

    def set(self, value: float) -> None:
        self._parent.calls.append((self._key, value))


def _prometheus_stub() -> ModuleType:
    mod = ModuleType("prometheus_client")
    mod.Counter = FakeMetric
    mod.Gauge = FakeMetric
    mod.Histogram = FakeMetric
    mod.start_http_server = lambda *a, **kw: None
    return mod


def _psycopg_pool_stub() -> ModuleType:
    mod = ModuleType("psycopg_pool")

    class AsyncConnectionPool:  # referenced only as a type annotation
        pass

    class PoolTimeout(Exception):
        """Real PoolTimeout carries no sqlstate either, which is the point."""

    mod.AsyncConnectionPool = AsyncConnectionPool
    mod.PoolTimeout = PoolTimeout
    return mod


def _nats_stubs() -> dict[str, ModuleType]:
    nats = ModuleType("nats")
    errors = ModuleType("nats.errors")
    js = ModuleType("nats.js")
    api = ModuleType("nats.js.api")

    class TimeoutError(Exception):
        pass

    errors.TimeoutError = TimeoutError

    class AckPolicy:
        EXPLICIT = "explicit"

    class ConsumerConfig:
        def __init__(self, **kwargs):
            self.__dict__.update(kwargs)

    api.AckPolicy = AckPolicy
    api.ConsumerConfig = ConsumerConfig
    js.api = api
    nats.errors = errors
    nats.js = js
    nats.connect = None  # never called; consume() is not exercised here

    return {
        "nats": nats,
        "nats.errors": errors,
        "nats.js": js,
        "nats.js.api": api,
    }


def _stubs() -> dict[str, ModuleType]:
    stubs = {
        "prometheus_client": _prometheus_stub(),
        "psycopg_pool": _psycopg_pool_stub(),
    }
    stubs.update(_nats_stubs())
    return stubs


def import_processor(module: str):
    """Import a stream-processor module, stubbing only its missing deps.

    The stubs are removed from `sys.modules` before returning, so no other test
    file can pick them up by accident.
    """
    stubs = _stubs()
    saved = {name: sys.modules.get(name) for name in stubs}
    sys.modules.update(stubs)
    try:
        return import_service("stream-processor", module)
    finally:
        for name, previous in saved.items():
            if previous is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = previous
