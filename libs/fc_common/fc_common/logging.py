"""Structured JSON logging.

Every line carries `vehicle_id` and `batch_id` where they are known, so a single
batch can be followed across all seven hops of the pipeline with one grep.
Plain-text logs are a false economy in an async fan-out like this one.
"""

import json
import logging
import os
import sys
from datetime import datetime, timezone

# Attributes LogRecord always has; anything else was passed via `extra=` and is
# therefore interesting.
_STANDARD = set(
    logging.LogRecord("", 0, "", 0, "", (), None).__dict__
) | {"message", "asctime", "taskName"}


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload = {
            "ts": datetime.fromtimestamp(record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "service": getattr(record, "service", None) or _SERVICE,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        for key, value in record.__dict__.items():
            if key not in _STANDARD and key != "service":
                payload[key] = value
        if record.exc_info:
            payload["exc"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


_SERVICE = "unknown"


def setup(service: str) -> logging.Logger:
    """Install the JSON formatter and return the service's root logger."""
    global _SERVICE
    _SERVICE = service

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(JsonFormatter())

    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(os.getenv("LOG_LEVEL", "INFO").upper())

    # uvicorn installs its own handlers; make them use ours too.
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error"):
        lg = logging.getLogger(name)

        # ...except where uvicorn was told not to log at all. `--no-access-log`
        # empties this logger's handlers and sets propagate False
        # (uvicorn/config.py:392), and that happens in Config.__init__, i.e.
        # *before* the app is imported and therefore before this function
        # runs. Clearing handlers and forcing propagate True here put the
        # access log straight back via the root handler below, because uvicorn
        # re-decides per connection with `hasHandlers()`
        # (httptools_impl.py:58), which walks to the root. The flag was
        # silently undone, which is why ingest-api logged access lines it had
        # explicitly disabled.
        #
        # The discriminator is the full signature, both halves of it:
        # uvicorn's disabled state is `handlers == [] and propagate False`,
        # while the state this function leaves behind is `handlers == [] and
        # propagate True`. Testing the handler list alone would make a
        # *second* setup() call read its own output as "uvicorn disabled this"
        # and silently kill the access log — a logging failure conditional on
        # call count, which cannot happen today (one import per process, no
        # --reload) and would be thoroughly confusing when it did.
        if name == "uvicorn.access" and not lg.handlers and not lg.propagate:
            continue

        lg.handlers.clear()
        lg.propagate = True

    return logging.getLogger(service)
