"""fleet-api — the read path. Everything the web UI knows comes from here.

Mirror image of ingest-api: that service is the only way telemetry gets *in*,
this one is the only way it comes back *out*. The asymmetry in their security
models follows from that. Ingest authenticates a machine with a client
certificate and binds loopback behind Envoy; this authenticates a person and
sits behind ingress-nginx, so it binds 0.0.0.0 and its probes are plain
httpGet.

Scope is in SQL, not here — see queries.py. The routes below pass the caller's
scope through and otherwise do presentation: deriving a status chip, choosing a
bucket width, turning an empty result into a 404.

Today this is read-only plus one write (acknowledging an alert). Device
provisioning — POST /api/v1/devices, DELETE .../cert (§7.2) — is not here: it
signs certificates, which needs the cert-manager CA seam and belongs with the
Keycloak work rather than ahead of it.
"""

from contextlib import asynccontextmanager
from datetime import date, datetime
from decimal import Decimal

from fastapi import Depends, FastAPI, Header, Path, Query, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest
from psycopg import OperationalError
from psycopg.rows import dict_row
from psycopg_pool import AsyncConnectionPool, PoolTimeout

from app import queries
from app.identity import Caller, from_headers
from app.settings import settings
from fc_common import METRICS
from fc_common.logging import setup

log = setup("fleet-api")

REQUESTS = Counter(
    "fleet_api_requests_total", "API requests", ["route", "status"]
)
# The label is `statement`, not `route`, because that is what it holds and the
# two are genuinely different vocabularies: REQUESTS is labelled with the route
# template, which is what an HTTP dashboard is about, while this is labelled
# with the statement `_fetch` ran — and one route can run two of them (`series`
# confirms the vehicle on the empty path, `ack` falls back to ACK_LOOKUP). It
# was called `route` while meaning statement, which would have made the first
# dashboard built on it quietly wrong. Renamed rather than re-documented
# because nothing consumes this metric yet: no dashboard, no alert rule, no
# recording rule anywhere in the repo.
QUERY_SECONDS = Histogram(
    "fleet_api_query_duration_seconds", "Database time per statement", ["statement"]
)

_pool: AsyncConnectionPool | None = None


@asynccontextmanager
async def lifespan(_: FastAPI):
    global _pool
    _pool = AsyncConnectionPool(
        settings.db_dsn,
        min_size=settings.db_pool_min,
        max_size=settings.db_pool_max,
        # Bound on *acquiring* a connection, not on using one. The default is
        # 30 s, which is long enough that an exhausted pool looks like a hung
        # service; five seconds makes it a 503 (see _Unavailable) while the
        # caller is still watching.
        timeout=settings.db_pool_timeout_s,
        # statement_timeout as a libpq connection option rather than a `SET
        # LOCAL` in _fetch: it applies to every statement on every connection
        # without costing a round trip per query, and it survives any statement
        # added later. Without it, one `?hours=24` scan holds a pool slot for as
        # long as the database is willing to work on it.
        kwargs={"options": f"-c statement_timeout={settings.statement_timeout_ms}"},
        # Same as the processor: constructing a pool that connects eagerly
        # makes the service's start-up depend on the database being up at that
        # instant, which under Kubernetes it frequently is not.
        open=False,
    )
    # wait=False, because `wait=True, timeout=60` reinstates exactly the
    # start-up dependency the comment above rejects: a TimescaleDB restart or a
    # PVC reattach longer than a minute would make lifespan raise, uvicorn
    # exit, and both replicas CrashLoopBackOff with exponential backoff — so
    # the API would stay down well after the database came back. /readyz exists
    # to express "up but not yet able to serve" and is already the
    # readinessProbe, so readiness gates traffic instead.
    await _pool.open(wait=False)
    log.info("database pool open (connections are established lazily)")
    try:
        yield
    finally:
        await _pool.close()


app = FastAPI(title="FleetController fleet-api", version="0.1.0", lifespan=lifespan)


# --------------------------------------------------------------------------- #
# Observability
#
# One middleware counts every response, including the ones no route body ever
# returns. Incrementing REQUESTS inside the handlers instead meant the metric
# covered the success and expected-error paths and *nothing else*, so a 500 was
# missing from it entirely — and with `--no-access-log` there was no request
# log either. A Pipeline Health panel built on this metric drew a flat healthy
# line while every request failed.
# --------------------------------------------------------------------------- #


def _route_label(request: Request) -> str:
    """A bounded, server-defined name for the route that handled this request.

    Prefers the matched route's template (`/api/v1/vehicles/{vehicle_id}`), and
    falls back to the endpoint function's name. Both are populated by the router
    into the *same* scope dict this middleware holds, before the endpoint runs
    and therefore before the response starts — which is what makes them readable
    after `call_next` returns.

    Two sources rather than one because which keys the router puts in the child
    scope has changed across Starlette versions, and getting it wrong fails
    silently in the worst possible way: every series would collapse into the
    fallback and the counter would look fine while telling you nothing. This
    service's dependencies are pinned but not hash-locked, so "it works on the
    version I checked" is not the same as "it works".

    The last resort is the *constant* "unmatched", never `request.url.path`: a
    404 for an arbitrary path must not mint a new label value, or any scanner
    pointed at this service turns the counter into an unbounded-cardinality
    series and takes Prometheus with it.
    """
    path = getattr(request.scope.get("route"), "path", None)
    if path:
        return path
    name = getattr(request.scope.get("endpoint"), "__name__", None)
    if name:
        return name
    return "unmatched"


@app.middleware("http")
async def _count_requests(request: Request, call_next):
    try:
        response = await call_next(request)
    except Exception:
        # Starlette's handler for a bare Exception lives in ServerErrorMiddleware,
        # *outside* this one, so an unhandled error passes through here on its
        # way out. Count it, then re-raise so that handler still shapes the body.
        REQUESTS.labels(route=_route_label(request), status="500").inc()
        raise
    REQUESTS.labels(
        route=_route_label(request), status=str(response.status_code)
    ).inc()
    return response


@app.exception_handler(Exception)
async def _unhandled(request: Request, exc: Exception) -> Response:
    """Last resort. The 500 is already counted by the middleware above."""
    log.error(
        "unhandled error",
        extra={
            "route": _route_label(request),
            "error": f"{type(exc).__name__}: {exc}"[:300],
        },
    )
    return JSONResponse({"detail": "internal error"}, status_code=500)


# --------------------------------------------------------------------------- #
# Identity
# --------------------------------------------------------------------------- #


class _Unauthorized(Exception):
    pass


class _Unavailable(Exception):
    """The database could not be reached, or took too long.

    Distinct from a 500 because it is the caller's cue to retry rather than a
    bug: an exhausted pool (PoolTimeout) and a statement cancelled by
    statement_timeout (QueryCanceled, an OperationalError) are both transient
    and both used to surface as an uncounted 500 after a 30-second wait.
    """


async def caller(
    x_fleet_user: str | None = Header(default=None),
    x_fleet_role: str | None = Header(default=None),
) -> Caller:
    """FastAPI dependency: every scoped route takes this, so none can skip it."""
    who = from_headers(
        x_fleet_user,
        x_fleet_role,
        allow_dev_identity=settings.allow_dev_identity,
        default_user=settings.dev_user_id,
        default_role=settings.dev_role,
    )
    if who is None:
        # Raising here rather than returning None keeps the 401 out of every
        # route body. The headers are named in the challenge because there is
        # no token endpoint to point at yet.
        raise _Unauthorized()
    return who


@app.exception_handler(_Unauthorized)
async def _unauthorized(_: Request, __: _Unauthorized) -> Response:
    return JSONResponse(
        {"detail": "no usable identity (X-Fleet-User / X-Fleet-Role)"},
        status_code=401,
    )


@app.exception_handler(_Unavailable)
async def _unavailable(_: Request, __: _Unavailable) -> Response:
    # Same contract ingest-api offers when JetStream is unreachable: 503 plus a
    # Retry-After, so a client backs off instead of hammering a loaded database.
    return JSONResponse(
        {"detail": "database unavailable, retry shortly"},
        status_code=503,
        headers={"Retry-After": "5"},
    )


def _scope(who: Caller) -> dict:
    """The two parameters every statement in queries.py expects."""
    return {"whole_fleet": who.sees_whole_fleet, "user_id": who.user_id}


def _stale() -> dict:
    """The reading window FLEET and SUMMARY bound themselves on.

    One value, one place: it is the same number `_status()` uses to call a
    vehicle offline, which is what makes a wider window in SQL pure waste.

    A number, not `f"{n} seconds"`. This is server-side config and an int, so
    the exponent-notation bug that made `?hours=1e-8` a 500 could not have bitten
    here — but queries.py's third convention is that *no* interval is built from
    text, and leaving one instance behind would be the precedent the next
    interval gets copied from.
    """
    return {"stale_s": float(settings.stale_after_seconds)}


# --------------------------------------------------------------------------- #
# Plumbing
# --------------------------------------------------------------------------- #


async def _fetch(statement: str, sql: str, params: dict) -> list[dict]:
    """Run one statement. `statement` is its label, not a route name — see
    QUERY_SECONDS, and note `series` and `ack` each pass two different ones."""
    assert _pool is not None  # lifespan opened it
    try:
        with QUERY_SECONDS.labels(statement=statement).time():
            async with _pool.connection() as conn:
                async with conn.cursor(row_factory=dict_row) as cur:
                    await cur.execute(sql, params)
                    return await cur.fetchall() if cur.description else []
    except (PoolTimeout, OperationalError) as exc:
        # Every call site funnels through here, so this is the one place that
        # has to know the difference between "the database said no" and "the
        # service is broken". Raised rather than returned so no route body has
        # to remember to check.
        log.warning(
            "database unavailable",
            extra={"statement": statement, "error": f"{type(exc).__name__}: {exc}"[:200]},
        )
        raise _Unavailable() from exc


def _ok(payload) -> JSONResponse:
    return JSONResponse(_encode(payload))


def _not_found(detail: str) -> JSONResponse:
    # 404 rather than 403 for anything the caller may not see (§6.6).
    return JSONResponse({"detail": detail}, status_code=404)


def _encode(value):
    """datetime/Decimal to JSON, without pulling in a serialisation layer.

    Every timestamp in the schema is TIMESTAMPTZ, so isoformat() carries the
    offset and the browser can render local time without guessing.
    """
    if isinstance(value, dict):
        return {k: _encode(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_encode(v) for v in value]
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    if isinstance(value, Decimal):
        return float(value)
    return value


def _status(row: dict) -> str:
    """The grid's chip. Offline beats alerting: a car that stopped reporting
    mid-overheat is not "warn", it is unknown, and saying otherwise is the
    reassuring-but-wrong reading."""
    last_seen = row.get("last_seen")
    if last_seen is None:
        return "offline"
    age = (datetime.now(tz=last_seen.tzinfo) - last_seen).total_seconds()
    if age > settings.stale_after_seconds:
        return "offline"
    if row.get("has_critical"):
        return "critical"
    if row.get("open_alerts"):
        return "warn"
    return "ok"


def _shape_vehicle(row: dict) -> dict:
    row = dict(row)
    row["status"] = _status(row)
    row["open_alerts"] = int(row.get("open_alerts") or 0)
    return row


# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #


@app.get("/api/v1/summary")
async def summary(who: Caller = Depends(caller)) -> Response:
    rows = await _fetch(
        "summary",
        queries.SUMMARY,
        _scope(who) | _stale(),
    )
    return _ok(rows[0] | {"role": who.role, "user_id": who.user_id})


@app.get("/api/v1/vehicles")
async def list_vehicles(who: Caller = Depends(caller)) -> Response:
    rows = await _fetch(
        "vehicles",
        queries.FLEET,
        _scope(who) | _stale() | {"vehicle_id": None},
    )
    return _ok([_shape_vehicle(r) for r in rows])


@app.get("/api/v1/vehicles/{vehicle_id}")
async def get_vehicle(
    vehicle_id: str = Path(max_length=64),
    who: Caller = Depends(caller),
) -> Response:
    rows = await _fetch(
        "vehicle",
        queries.FLEET,
        _scope(who) | _stale() | {"vehicle_id": vehicle_id},
    )
    if not rows:
        return _not_found(f"no vehicle '{vehicle_id}'")
    return _ok(_shape_vehicle(rows[0]))


@app.get("/api/v1/vehicles/{vehicle_id}/series")
async def get_series(
    vehicle_id: str = Path(max_length=64),
    metric: list[str] = Query(default=["speed", "coolant_temp"]),
    hours: float = Query(default=1.0, gt=0),
    who: Caller = Depends(caller),
) -> Response:
    unknown = [m for m in metric if m not in METRICS]
    if unknown:
        # The known set is fc_common's, so this list cannot drift from what the
        # sim actually emits (§5.1).
        return JSONResponse(
            {"detail": f"unknown metric(s): {', '.join(sorted(unknown))}"},
            status_code=400,
        )

    # Clamped and shaped in queries.py, beside the statement that consumes it,
    # and as numbers rather than interval text — see series_window.
    window = queries.series_window(
        hours,
        max_window_hours=settings.max_window_hours,
        max_series_points=settings.max_series_points,
    )

    rows = await _fetch(
        "series",
        queries.SERIES,
        _scope(who)
        | {
            "vehicle_id": vehicle_id,
            "metrics": list(metric),
            "window_s": window["window_seconds"],
            "bucket_s": window["bucket_seconds"],
        },
    )

    # An empty result is ambiguous — no such vehicle, not yours, or simply no
    # readings in the window — so confirm the vehicle before deciding. Only on
    # the empty path, so the common case stays one round trip.
    if not rows:
        exists = await _fetch(
            "series",
            queries.FLEET,
            _scope(who) | _stale() | {"vehicle_id": vehicle_id},
        )
        if not exists:
            return _not_found(f"no vehicle '{vehicle_id}'")

    series: dict[str, list] = {m: [] for m in metric}
    for row in rows:
        series[row["metric"]].append(
            {
                "ts": row["ts"],
                "avg": row["avg"],
                "min": row["min"],
                "max": row["max"],
            }
        )
    return _ok(
        {
            "vehicle_id": vehicle_id,
            # Both back out as the same JSON types the UI already reads: an
            # integer bucket width and a float window.
            "bucket_seconds": int(window["bucket_seconds"]),
            "window_hours": window["hours"],
            "units": {m: METRICS[m].unit for m in metric},
            "series": series,
        },
    )


@app.get("/api/v1/vehicles/{vehicle_id}/trips")
async def get_trips(
    vehicle_id: str = Path(max_length=64),
    limit: int = Query(default=20, ge=1),
    who: Caller = Depends(caller),
) -> Response:
    rows = await _fetch(
        "trips",
        queries.TRIPS,
        _scope(who)
        | {"vehicle_id": vehicle_id, "limit": min(limit, settings.max_rows)},
    )
    return _ok(rows)


@app.get("/api/v1/alerts")
async def list_alerts(
    vehicle_id: str | None = Query(default=None, max_length=64),
    only_open: bool = Query(default=True),
    limit: int = Query(default=100, ge=1),
    who: Caller = Depends(caller),
) -> Response:
    rows = await _fetch(
        "alerts",
        queries.ALERTS,
        _scope(who)
        | {
            "vehicle_id": vehicle_id,
            "only_open": only_open,
            "limit": min(limit, settings.max_rows),
        },
    )
    return _ok(rows)


@app.post("/api/v1/alerts/{alert_id}/ack")
async def ack_alert(
    alert_id: int = Path(ge=1),
    who: Caller = Depends(caller),
) -> Response:
    # The one write in this service, and the only route that asks whether the
    # caller was actually *authenticated* rather than merely resolved.
    #
    # `Caller.verified` has existed since this module was written and was read
    # nowhere, so the dev header path — which sets it False, because a header is
    # not a credential — could write. That made the ack a CSRF target: the route
    # needs no custom header, so a cross-site `<form method="POST">` is a
    # CORS-*simple* request (no preflight, no CORSMiddleware required, request
    # delivered, row committed), and `alert_id` is a BIGSERIAL, so a loop over
    # 1..N from any page an operator visits mass-acknowledges the fleet. The
    # attacker never needs to read a response, so same-origin policy does not
    # help.
    #
    # Gating on `verified` makes the whole dev path read-only, which is what the
    # plan's containment argument ("reachable solely through the SSH bastion
    # tunnel") already assumes it is. P3's JWT path sets verified=True and this
    # route starts working again with no change here.
    #
    # 404 rather than 401/403, via the same helper every other route uses: the
    # §6.6 rule is that a caller who may not act on an alert learns nothing
    # about whether it exists, and an unverified caller may not act on any.
    #
    # `allow_dev_writes` is read here and nowhere else, so the demo flag cannot
    # quietly become a general-purpose write permission: a second write route
    # would have to name it again, in its own diff, where a reviewer sees it.
    if not who.may_write(allow_dev_writes=settings.allow_dev_writes):
        log.warning(
            "unverified caller attempted a write",
            extra={"alert_id": alert_id, "role": who.role},
        )
        return _not_found(f"no alert {alert_id}")

    params = _scope(who) | {"alert_id": alert_id}
    rows = await _fetch("ack", queries.ACK, params)
    if rows:
        log.info(
            "alert acknowledged",
            extra={"alert_id": alert_id, "by": who.user_id, "role": who.role},
        )
        return _ok(rows[0])

    # Nothing updated: either already acknowledged, or not visible to this
    # caller. The lookup tells those apart — and collapses "no such alert" and
    # "someone else's alert" into the same 404.
    existing = await _fetch("ack", queries.ACK_LOOKUP, params)
    if not existing:
        return _not_found(f"no alert {alert_id}")
    return _ok(existing[0])


# --------------------------------------------------------------------------- #
# Operational endpoints. Not under /api, so the Ingress does not expose them.
# --------------------------------------------------------------------------- #


@app.get("/healthz")
async def healthz() -> dict:
    """Liveness: the process is up. Deliberately does not touch the database —
    a database blip should not restart a pod that would recover on its own."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> Response:
    """Readiness: we can actually answer a query right now."""
    try:
        await _fetch("readyz", queries.READYZ, {})
    except Exception as exc:  # noqa: BLE001
        log.warning("not ready", extra={"error": str(exc)[:200]})
        return JSONResponse({"status": "no database"}, status_code=503)
    return JSONResponse({"status": "ok"})


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)
