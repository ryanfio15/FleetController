"""`--no-access-log` has to survive `setup()`.

This is the half of A-012 that was a premise error rather than a gap. The
finding said a successful ingest produced no log line anywhere because uvicorn
runs with `--no-access-log`; in fact the flag was being silently undone.

The mechanism is an ordering collision. `uvicorn.config` disables the access
logger in `Config.__init__` — handlers emptied, `propagate` set False — which
happens *before* the application module is imported. `setup()` then ran at
import time and unconditionally cleared handlers and set `propagate = True` on
every uvicorn logger, and uvicorn re-decides per connection with
`hasHandlers()`, which walks up to the root logger our JSON handler sits on. So
the access log came back, in JSON, carrying neither `vehicle_id` nor `batch_id`
and with a peer address that is always `127.0.0.1` because the sidecar is the
client.

The discriminator `setup()` uses is both halves of the signature, and the
states below are **measured**, not assumed — driven through uvicorn 0.34.0's
real `Config.__init__` in the pinned image:

    uvicorn access_log=True  (default)   handlers=1  propagate=False
    uvicorn access_log=False (the flag)  handlers=0  propagate=False
    after setup(), enabled arm           handlers=0  propagate=True
    after setup(), disabled arm          handlers=0  propagate=False

So "deliberately off" is `handlers == [] and propagate False`, and the state
`setup()` itself leaves in the enabled case is `handlers == [] and propagate
True`. The two are distinguishable only if both halves are checked: testing
the empty handler list alone would make a second `setup()` call read its own
output as the flag and silently kill a legitimate access log.

These need nothing but the standard library and `fc_common`, so unlike the
other two new files they execute in the `fc_common`-only environment too.
"""

import logging

import pytest

from fc_common.logging import setup

UVICORN_LOGGERS = ("uvicorn", "uvicorn.access", "uvicorn.error")


@pytest.fixture(autouse=True)
def restore_logging():
    """`setup()` mutates global logger state; put it all back afterwards."""
    root = logging.getLogger()
    saved_root = (list(root.handlers), root.level)
    saved = {
        name: (list(logging.getLogger(name).handlers), logging.getLogger(name).propagate)
        for name in UVICORN_LOGGERS
    }
    yield
    root.handlers[:] = saved_root[0]
    root.setLevel(saved_root[1])
    for name, (handlers, propagate) in saved.items():
        logger = logging.getLogger(name)
        logger.handlers[:] = handlers
        logger.propagate = propagate


def test_a_deliberately_disabled_access_log_stays_off():
    """Exactly what `--no-access-log` leaves behind.

    `uvicorn/config.py:392` sets *both* halves — `handlers = []` and
    `propagate = False` — and both halves are the signal. An empty handler
    list on its own is ambiguous: it is also what this function leaves behind
    after rehoming, and reading that as "disabled" is how a second setup()
    call would silently kill the access log.
    """
    access = logging.getLogger("uvicorn.access")
    access.handlers.clear()
    access.propagate = False

    setup("ingest-api")

    assert access.handlers == []
    assert access.propagate is False, "the flag must not be silently undone"


def test_an_enabled_access_log_is_rehomed_onto_the_json_formatter():
    """The other services do not pass the flag and must keep their access log.

    uvicorn's default config gives this logger exactly one handler; the empty
    list is what distinguishes "deliberately off" from "on, with uvicorn's own
    plain-text handler".
    """
    access = logging.getLogger("uvicorn.access")
    access.handlers[:] = [logging.NullHandler()]
    access.propagate = False

    setup("fleet-api")

    assert access.handlers == [], "uvicorn's plain-text handler must be dropped"
    assert access.propagate is True, "so records reach the JSON handler on root"


def test_calling_setup_twice_does_not_kill_an_enabled_access_log():
    """The trap in testing the handler list alone.

    The first call leaves `handlers == []` and `propagate True`. If "empty
    handlers" were the whole signal, a second call would read its own output
    as "uvicorn disabled this" and turn propagation off — a logging failure
    conditional on how many times a function was called. Cannot happen today
    (one import per process, no --reload) and would be baffling if it did.
    """
    access = logging.getLogger("uvicorn.access")
    access.handlers[:] = [logging.NullHandler()]
    access.propagate = False

    setup("fleet-api")
    assert access.propagate is True

    setup("fleet-api")
    assert access.propagate is True, "idempotent, not self-disabling"


def test_the_error_logger_is_always_rehomed():
    """Startup and shutdown lines are not access logs and are never suppressed."""
    error = logging.getLogger("uvicorn.error")
    error.handlers[:] = [logging.NullHandler()]
    error.propagate = False

    setup("ingest-api")

    assert error.handlers == []
    assert error.propagate is True


def test_the_root_handler_emits_json_with_extras():
    """The formatter is what makes `batch_id` greppable across seven hops."""
    import json

    setup("ingest-api")
    handler = logging.getLogger().handlers[0]
    record = logging.LogRecord(
        name="ingest-api",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="batch accepted",
        args=(),
        exc_info=None,
    )
    record.vehicle_id = "sim-car-0"
    record.batch_id = "0123456789abcdef"

    payload = json.loads(handler.formatter.format(record))
    assert payload["msg"] == "batch accepted"
    assert payload["vehicle_id"] == "sim-car-0"
    assert payload["batch_id"] == "0123456789abcdef"
    assert payload["service"] == "ingest-api"
