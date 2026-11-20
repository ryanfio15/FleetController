"""Regression tests for the fleet-api and web-ui hardening pass (findings A-201..A-210).

One test per finding, each one written so that reverting the fix fails it.

**Why so much of this reads source text instead of importing the service.** The
CI `test` job installs `./libs/fc_common` and `pytest` and nothing else, on
purpose — the unit tests are supposed to run without a container or a database.
`app/main.py` imports fastapi, psycopg, psycopg_pool and prometheus_client, none
of which are present there (or on the author's machine). A
`pytest.importorskip("fastapi")` would therefore make every assertion about
main.py skip in the only place that runs them automatically, and a guarantee
like "no new endpoint can ship ungated" is worth nothing if it is skipped in CI.

So main.py is checked with `ast`, which is in the standard library and reads the
real file. That is weaker than runtime introspection — it checks the code that
is written, not the app that is built — but it is the strongest check that
actually executes. Where the module needs no third-party import at all
(`app.queries`, `app.identity`, `app.settings`, whose only dependency arrives
with fc_common) it is imported and exercised properly, which is why those
modules were kept dependency-free in the first place.

The nginx and web-ui assertions are text, because those files have no other form
of automated checking anywhere in this repo — `app.js` has no package manifest
by design, so there is no linter, no bundler and no `npm audit` to lean on.
"""

import ast
import copy
import re
from pathlib import Path

import pytest
from conftest import import_service

ROOT = Path(__file__).resolve().parents[2]
FLEET_API = ROOT / "services" / "fleet-api"
WEB_UI = ROOT / "services" / "web-ui"

MAIN_PY = FLEET_API / "app" / "main.py"
APP_JS = WEB_UI / "public" / "app.js"
INDEX_HTML = WEB_UI / "public" / "index.html"
STYLES_CSS = WEB_UI / "public" / "styles.css"
UI_NGINX = WEB_UI / "nginx.conf"
GATEWAY_NGINX = ROOT / "deploy" / "compose" / "web-ui-gateway.conf"

# A DSN shaped like the real one but obviously not a credential. Needed because
# FLEET_DB_DSN is now required (A-210), so importing the settings module without
# it is itself one of the tests below.
TEST_DSN = "postgresql://unit-test@127.0.0.1:5432/unit-test"

OWNER_A = "11111111-1111-1111-1111-111111111111"

queries = import_service("fleet-api", "app.queries")
identity = import_service("fleet-api", "app.identity")

MAIN_SRC = MAIN_PY.read_text(encoding="utf-8")
MAIN_AST = ast.parse(MAIN_SRC)


# --------------------------------------------------------------------- helpers


def _functions(tree: ast.AST) -> dict[str, ast.AST]:
    return {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
    }


MAIN_FUNCS = _functions(MAIN_AST)


def _code(node) -> str:
    """A function's *code*, with its comments and docstring removed.

    Needed because several assertions below are negative — "`wait=True` must not
    appear", "the label must not come from `request.url.path`" — and this file's
    prose explains at length why those were wrong. Matching on raw source would
    make the explanation of a fix look like the defect. `ast.unparse` drops
    comments by construction; the docstring has to be popped by hand. Quotes are
    normalised to single because that is what unparse emits.
    """
    node = copy.deepcopy(node)
    body = list(node.body)
    if (
        body
        and isinstance(body[0], ast.Expr)
        and isinstance(body[0].value, ast.Constant)
        and isinstance(body[0].value.value, str)
    ):
        node.body = body[1:] or [ast.Pass()]
    return ast.unparse(node).replace('"', "'")


def _route_decorators(node) -> list[tuple[str, str]]:
    """(http method, path) for each `@app.<verb>("...")` on a function."""
    found = []
    for dec in node.decorator_list:
        if not isinstance(dec, ast.Call) or not isinstance(dec.func, ast.Attribute):
            continue
        if not (isinstance(dec.func.value, ast.Name) and dec.func.value.id == "app"):
            continue
        if dec.func.attr not in {"get", "post", "put", "patch", "delete"}:
            continue
        if dec.args and isinstance(dec.args[0], ast.Constant):
            found.append((dec.func.attr, dec.args[0].value))
    return found


def _api_routes() -> list[tuple[str, str, object]]:
    out = []
    for node in MAIN_FUNCS.values():
        for method, path in _route_decorators(node):
            if path.startswith("/api/"):
                out.append((method, path, node))
    return out


def _depends_on_caller(node) -> bool:
    """True if the function takes a parameter defaulted to `Depends(caller)`."""
    for default in list(node.args.defaults) + list(node.args.kw_defaults):
        if (
            isinstance(default, ast.Call)
            and isinstance(default.func, ast.Name)
            and default.func.id == "Depends"
            and default.args
            and isinstance(default.args[0], ast.Name)
            and default.args[0].id == "caller"
        ):
            return True
    return False


def _calls_named(tree, name: str) -> list[ast.Call]:
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == name
    ]


def _js_function(src: str, name: str) -> str:
    """One top-level function's body out of app.js, by brace matching.

    app.js has no module system and no package manifest by design, so there is
    no linter or parser available to ask. Brace counting is enough here because
    the file is one flat list of top-level functions and every brace inside is
    balanced (template literals in it contain no stray braces).
    """
    start = src.index(f"function {name}(")
    depth = 0
    for i in range(src.index("{", start), len(src)):
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
            if depth == 0:
                return src[start:i + 1]
    raise AssertionError(f"unbalanced braces reading {name} out of app.js")


def _settings(monkeypatch, **env):
    """Import a fresh `app.settings` with a controlled environment."""
    monkeypatch.setenv("FLEET_DB_DSN", TEST_DSN)
    for key in (
        "FLEET_ALLOW_DEV_IDENTITY",
        "FLEET_DEV_ROLE",
        "FLEET_MAX_WINDOW_HOURS",
        "FLEET_DB_POOL_MAX",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in env.items():
        monkeypatch.setenv(key, value)
    return import_service("fleet-api", "app.settings").settings


# ------------------------------------------------- A-202: dev identity default


def test_dev_identity_defaults_to_disabled(monkeypatch):
    """The flag that disables all authentication must default to the safe state.

    Both deployment paths set FLEET_ALLOW_DEV_IDENTITY explicitly, so today the
    default is unreachable — which was exactly the problem: safety depended on
    the config being present rather than on the default being right. A new
    overlay, a Helm chart or a bare `docker run` that forgets the variable now
    gets a hard 401 instead of silently getting no authentication at all.
    """
    assert _settings(monkeypatch).allow_dev_identity is False


def test_the_explicit_opt_in_still_works(monkeypatch):
    # The inverted default must not make the demo unconfigurable: the two
    # deployment paths that do set it keep behaving exactly as before.
    assert _settings(monkeypatch, FLEET_ALLOW_DEV_IDENTITY="true").allow_dev_identity is True


# ------------------------------------------- A-203: the credential-less caller


def test_no_header_request_is_not_admin(monkeypatch):
    """A request carrying no credentials of any kind must land in the narrow scope.

    The fallback role was `admin`, so a caller who sent nothing was authorized
    over the whole fleet — and `networkpolicy.yaml` lets any pod in the namespace
    reach port 8081 on the stated grounds that "the boundary is the role check".
    The role check is not a boundary for a caller who supplies no role, so
    vehicle-sim or grafana could `curl fleet-api:8081/api/v1/vehicles` and get
    the fleet. `owner` is the narrowest role, so it is what nothing resolves to.
    """
    settings = _settings(monkeypatch, FLEET_ALLOW_DEV_IDENTITY="true")
    assert settings.dev_role == "owner"

    who = identity.from_headers(
        None,
        None,
        allow_dev_identity=settings.allow_dev_identity,
        default_user=settings.dev_user_id,
        default_role=settings.dev_role,
    )
    assert who is not None
    assert who.role != "admin"
    assert who.sees_whole_fleet is False
    assert who.verified is False


def test_the_write_path_is_gated_on_a_verified_caller():
    """`ack_alert` must refuse an unverified caller before it writes.

    POST /api/v1/alerts/{id}/ack needs no custom header, which makes a
    cross-site `<form method="POST">` a CORS-*simple* request: no preflight, no
    CORSMiddleware required, the request is delivered and the row commits. The
    attacker never reads the response, so same-origin policy does not help, and
    `alert_id` is a BIGSERIAL, so a loop over 1..N mass-acknowledges the fleet
    from any page an operator happens to visit.

    `Caller.verified` already existed and was read nowhere. Gating the write on
    it makes the dev header path read-only, which is what the plan's containment
    argument already assumes it is.

    The ordering assertion is the point: a guard placed *after* the UPDATE would
    satisfy a grep and prevent nothing.
    """
    ack = MAIN_FUNCS["ack_alert"]

    verified_reads = [
        node.lineno
        for node in ast.walk(ack)
        if isinstance(node, ast.Attribute)
        and node.attr == "may_write"
        and isinstance(node.value, ast.Name)
        and node.value.id == "who"
    ]
    assert verified_reads, "ack_alert does not consult who.may_write at all"

    writes = [
        node.lineno
        for node in ast.walk(ack)
        if isinstance(node, ast.Attribute) and node.attr == "ACK"
    ]
    assert writes, "ack_alert no longer references queries.ACK"
    assert min(verified_reads) < min(writes), (
        "the verified check runs after the UPDATE, so it guards nothing"
    )

    # And the guard must be a negative one that returns, not a log line.
    guards = [
        node
        for node in ast.walk(ack)
        if isinstance(node, ast.If)
        and isinstance(node.test, ast.UnaryOp)
        and isinstance(node.test.op, ast.Not)
    ]
    assert guards, "who.verified is read but not used as an early-return guard"


def test_an_unverified_caller_learns_nothing_from_the_refusal():
    """The refusal must be the ordinary 404, not a distinguishable 401/403.

    §6.6's rule is that a caller who may not act on a resource cannot tell
    whether it exists. An unverified caller may not act on any alert, so the
    answer has to be the same `_not_found` every other unauthorised path
    returns — otherwise the write path becomes an oracle for alert IDs.
    """
    ack = MAIN_FUNCS["ack_alert"]
    guard_line = min(
        node.lineno
        for node in ast.walk(ack)
        if isinstance(node, ast.Attribute)
        and node.attr == "may_write"
        and isinstance(node.value, ast.Name)
        and node.value.id == "who"
    )
    refusals = [
        call.lineno
        for call in _calls_named(ack, "_not_found")
        if call.lineno >= guard_line
    ]
    assert refusals, "the unverified branch does not go through _not_found"
    # Nothing in this function may answer 401 or 403 and give the game away.
    assert not re.search(r"status_code=40[13]", _code(ack))


# ------------------------------- A-203: the demo-only write flag

CALLER_KW = {"user_id": OWNER_A, "role": "admin"}


def test_dev_writes_default_to_disabled(monkeypatch):
    """The flag is the concession, so the default must be the refusal."""
    assert _settings(monkeypatch).allow_dev_writes is False
    # And it is independent of allow_dev_identity: turning the header path on
    # must not turn writes on with it, or the pair collapses back into A-203.
    assert _settings(monkeypatch, FLEET_ALLOW_DEV_IDENTITY="true").allow_dev_writes is False


def test_an_unverified_caller_may_not_write_when_the_flag_is_off():
    """The gate as A-203 specified it, which is the production posture."""
    who = identity.Caller(verified=False, **CALLER_KW)
    assert who.may_write(allow_dev_writes=False) is False


def test_the_demo_flag_lets_the_dev_header_caller_ack():
    """What the flag buys, and the reason it exists: the documented
    `./fc.sh fault overheat` → Acknowledge walkthrough under Compose."""
    who = identity.Caller(verified=False, **CALLER_KW)
    assert who.may_write(allow_dev_writes=True) is True


def test_a_verified_caller_never_needs_the_flag():
    """P3's JWT path sets verified=True, so the flag becomes irrelevant rather
    than load-bearing — which is what makes it safe to delete later."""
    who = identity.Caller(verified=True, **CALLER_KW)
    assert who.may_write(allow_dev_writes=False) is True
    assert who.may_write(allow_dev_writes=True) is True


def test_the_flag_does_not_depend_on_the_role():
    """An admin on the dev path is no more authenticated than an owner is.

    If `admin` could write without the flag, the flag would be decoration and
    A-203's CSRF vector would be open for the role an attacker would pick.
    """
    for role in ("owner", "operator", "admin"):
        who = identity.Caller(user_id=OWNER_A, role=role, verified=False)
        assert who.may_write(allow_dev_writes=False) is False


def test_the_flag_unlocks_no_other_write_path():
    """Scoped to the one route, by construction and by this test.

    Two things are asserted, because the flag could grow in two directions.
    First, `allow_dev_writes` is read in exactly one function — a second reader
    would be a second thing the demo flag silently permits. Second, `ack` is
    still the *only* non-GET route, so a new write endpoint cannot appear and
    inherit the question without this failing.
    """
    readers = {
        fn.name
        for fn in MAIN_FUNCS.values()
        for node in ast.walk(fn)
        if isinstance(node, ast.Attribute) and node.attr == "allow_dev_writes"
    }
    assert readers == {"ack_alert"}, readers

    writes = [
        f"{method.upper()} {path}"
        for method, path, _node in _api_routes()
        if method != "get"
    ]
    assert writes == ["POST /api/v1/alerts/{alert_id}/ack"], writes


def test_compose_opts_in_and_kubernetes_does_not():
    """The seam. Compose is the only environment that may set this.

    `deploy/k8s/base/fleet-api.yaml` is read, never written, by this test — the
    cluster is protected by the *default* being closed, so the manifest earns
    its safety by staying silent. If a future change adds the variable there,
    this is the thing that objects.
    """
    compose = (ROOT / "deploy" / "compose" / "docker-compose.yml").read_text(encoding="utf-8")
    assert "FLEET_ALLOW_DEV_WRITES" in compose

    # Every manifest, not just fleet-api.yaml: a base ConfigMap or an overlay
    # patch is an equally good place to set it, and `.yml` is as valid as
    # `.yaml`. Scanning the whole tree means the assertion does not depend on
    # guessing which file a future change will pick.
    scanned = 0
    for manifest in (ROOT / "deploy" / "k8s").rglob("*"):
        if manifest.suffix not in {".yaml", ".yml"} or not manifest.is_file():
            continue
        scanned += 1
        assert "FLEET_ALLOW_DEV_WRITES" not in manifest.read_text(encoding="utf-8"), (
            f"{manifest} enables dev writes in the cluster; the closed default is "
            "what protects it, so no manifest should mention the flag at all"
        )
    assert scanned > 5, f"only scanned {scanned} manifests — the glob is broken, not the tree"

    # Deliberately NOT scanned: `deploy/k8s/overlays/*/secret.env`, which an
    # overlay secretGenerator could legitimately source a FLEET_* variable from.
    # Reading it would mean reading a secrets file, which the review guardrails
    # forbid outright, and there is no way to assert on contents without doing
    # so. Recorded as a known hole rather than papered over.


# ------------------------------------------- A-204: pool, timeouts, and the 503


def test_the_pool_is_sized_for_the_uis_fan_out(monkeypatch):
    """The detail view issues five concurrent requests per poll (app.js), so a
    four-connection pool was saturated by a single browser tab."""
    settings = _settings(monkeypatch)
    assert settings.db_pool_max >= 10
    assert settings.db_pool_min >= 1


def test_acquiring_a_connection_has_a_short_deadline(monkeypatch):
    """psycopg_pool's default acquire timeout is 30 s, which turns pool
    exhaustion into a hang followed by an uncaught PoolTimeout. The caller
    should get a fast, retryable answer instead."""
    settings = _settings(monkeypatch)
    assert 0 < settings.db_pool_timeout_s <= 10
    assert "timeout=settings.db_pool_timeout_s" in _code(MAIN_FUNCS["lifespan"])


def test_every_statement_has_a_server_side_timeout(monkeypatch):
    """Without statement_timeout, one `?hours=24` scan holds a pool slot for as
    long as the database is willing to work on it, and 20 of them in parallel
    take the API down for everyone — against the same single-replica
    TimescaleDB the write path depends on, so read abuse stalls ingestion.

    Set as a libpq connection option rather than a `SET LOCAL` in `_fetch`, so
    it covers statements added later without a round trip per query.
    """
    settings = _settings(monkeypatch)
    assert 0 < settings.statement_timeout_ms <= 30000
    assert "-c statement_timeout=" in _code(MAIN_FUNCS["lifespan"])


def test_a_database_timeout_is_a_counted_503_not_a_500():
    """PoolTimeout and OperationalError are transient and retryable, so they get
    503 + Retry-After — the same contract ingest-api offers when JetStream is
    unreachable — rather than a 500 that says "bug".

    QueryCanceled (what statement_timeout raises) is an OperationalError, so the
    timeout above lands on this path too. Caught in `_fetch` because every call
    site funnels through it, so no route body has to remember to check.
    """
    fetch_src = _code(MAIN_FUNCS["_fetch"])
    assert "PoolTimeout" in fetch_src
    assert "OperationalError" in fetch_src
    assert "_Unavailable" in fetch_src

    handler_src = _code(MAIN_FUNCS["_unavailable"])
    assert "status_code=503" in handler_src
    assert "Retry-After" in handler_src


def test_the_default_series_window_is_no_longer_a_day(monkeypatch):
    """`?hours=24` over ten metrics aggregates ~864,000 raw rows for one vehicle
    and the UI never asks for more than one hour."""
    assert _settings(monkeypatch).max_window_hours <= 6


# ------------------------------------------------- A-206: startup independence


def test_the_pool_does_not_make_startup_depend_on_the_database():
    """`open(wait=True, timeout=60)` reinstated exactly the dependency the
    comment above it rejects: a TimescaleDB restart or a PVC reattach longer
    than a minute makes lifespan raise, uvicorn exit, and both replicas
    CrashLoopBackOff with exponential backoff — so the API stays down well
    after the database comes back. /readyz exists to say "up but not yet able
    to serve" and is already the readinessProbe, so readiness gates traffic.
    """
    lifespan_src = _code(MAIN_FUNCS["lifespan"])
    assert "open(wait=False)" in lifespan_src
    assert "wait=True" not in lifespan_src


# --------------------------------------------------- A-207: 5xx observability


def test_every_response_is_counted_including_the_ones_no_route_returns():
    """The counter was incremented inside the route bodies, so it covered the
    success and expected-error paths and *nothing else* — every 5xx was missing
    from the metric entirely, and `--no-access-log` meant there was no request
    log either. A Pipeline Health panel built on it drew a flat healthy line
    while every request failed.

    So: one middleware does the counting, and no route body does any of it.
    """
    middleware = [
        node
        for node in MAIN_FUNCS.values()
        if any(
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "middleware"
            for dec in node.decorator_list
        )
    ]
    assert middleware, "no @app.middleware('http') is registered"

    spans = [(fn.lineno, max(n.lineno for n in ast.walk(fn) if hasattr(n, "lineno"))) for fn in middleware]
    counted = [
        node.lineno
        for node in ast.walk(MAIN_AST)
        if isinstance(node, ast.Attribute)
        and node.attr == "labels"
        and isinstance(node.value, ast.Name)
        and node.value.id == "REQUESTS"
    ]
    assert counted, "REQUESTS is never incremented"
    stray = [line for line in counted if not any(lo <= line <= hi for lo, hi in spans)]
    assert not stray, (
        f"REQUESTS.labels is called outside the middleware at line(s) {stray}; "
        "per-route counting is what left 5xx uncounted"
    )


def test_an_unhandled_exception_has_a_handler_that_logs():
    handlers = [
        node
        for node in MAIN_FUNCS.values()
        if any(
            isinstance(dec, ast.Call)
            and isinstance(dec.func, ast.Attribute)
            and dec.func.attr == "exception_handler"
            and dec.args
            and isinstance(dec.args[0], ast.Name)
            and dec.args[0].id == "Exception"
            for dec in node.decorator_list
        )
    ]
    assert handlers, "a bare Exception reaches the client with nothing logged"
    src = _code(handlers[0])
    assert "log." in src
    assert "status_code=500" in src


def test_the_request_label_cannot_be_driven_by_the_caller():
    """Cardinality guard. Labelling the counter with `request.url.path` would let
    any scanner mint a new Prometheus series per 404, which is how a metrics
    endpoint becomes the outage. The label must come from the matched route's
    template, with a constant fallback."""
    src = _code(MAIN_FUNCS["_route_label"])
    assert "request.url.path" not in src
    # Both server-defined sources, and a constant last resort. Reading only one
    # scope key would be a silent total failure if the router stopped setting
    # it: every series would collapse into the fallback and the counter would
    # look healthy while distinguishing nothing.
    assert "scope.get('route')" in src
    assert "scope.get('endpoint')" in src
    assert "'unmatched'" in src


def test_the_access_log_is_not_disabled():
    """The other half of "every 5xx is invisible": with --no-access-log, a 401
    from the identity dependency or a 503 from the pool produced no log line at
    all, because no route body runs on those paths."""
    dockerfile = (FLEET_API / "Dockerfile").read_text(encoding="utf-8")
    cmd = [line for line in dockerfile.splitlines() if line.startswith("CMD")]
    assert cmd, "fleet-api Dockerfile has no CMD"
    assert "--no-access-log" not in cmd[0]


# --------------------------------------------- A-208: numbers, not number-text


@pytest.mark.parametrize("hours", [1e-8, 1e-12, 0.0001, 1 / 60, 0.5])
def test_tiny_hours_does_not_produce_an_exponent_interval(hours):
    """The original defect, as a value test rather than a text one.

    `window_seconds = hours * 3600` was formatted with f"{...} seconds" and cast
    `%(window)s::interval`. Python switches to exponent notation below 1e-4, so
    `?hours=1e-8` rendered "3.6e-05 seconds", which Postgres's interval parser
    rejects — an uncaught DataError, i.e. an unlogged, uncounted 500, from a
    plain GET that `hours: float = Query(gt=0)` happily admits.

    Two independent guarantees are asserted: the clamp floors the window so the
    tiny values never arise, and formatting whatever does arrive still yields
    plain decimal notation — so the fix does not depend on the clamp alone.
    """
    window = queries.series_window(hours, max_window_hours=6, max_series_points=2000)

    assert window["window_seconds"] >= 1.0
    assert window["bucket_seconds"] >= 1.0
    for value in (window["window_seconds"], window["bucket_seconds"]):
        assert "e" not in f"{value}".lower(), f"{value!r} would format as an exponent"


def test_series_window_is_clamped_to_max_window_hours():
    """The ceiling, and the ceiling's purpose: the bucket must grow with the
    window so the response can never exceed max_series_points per metric,
    whatever is asked for."""
    points = 2000
    window = queries.series_window(99999, max_window_hours=6, max_series_points=points)
    assert window["hours"] == 6
    assert window["window_seconds"] == 6 * 3600
    assert window["window_seconds"] / window["bucket_seconds"] <= points


def test_the_bucket_is_ceiled_not_rounded():
    # Rounding down at the boundary puts the response one point over the cap.
    window = queries.series_window(1, max_window_hours=6, max_series_points=1700)
    assert window["bucket_seconds"] == 3.0  # 3600/1700 = 2.1…
    assert window["window_seconds"] / window["bucket_seconds"] <= 1700


# ------------------------------------------------------- A-210: required DSN


def test_db_dsn_is_required(monkeypatch):
    """No default, because a default here is a working database credential in
    git history forever *and* a silent fallback for any deployment path that
    forgets to inject one. Both existing paths set it, so this only breaks the
    paths that were already wrong — loudly, at import, instead of by connecting
    with the stack's de facto default password."""
    monkeypatch.delenv("FLEET_DB_DSN", raising=False)
    with pytest.raises(Exception) as caught:
        import_service("fleet-api", "app.settings")
    assert "db_dsn" in str(caught.value).lower()


def test_no_settings_default_contains_a_credential():
    """Belt and braces: no field default in this module may look like a DSN with
    an embedded password, whatever it is called."""
    src = (FLEET_API / "app" / "settings.py").read_text(encoding="utf-8")
    for line in src.splitlines():
        code = line.split("#", 1)[0]
        assert not re.search(r'=\s*"[a-z+]+://[^"]*@', code), line.strip()


# ------------------------------------------ route gating (no ungated endpoint)


def test_every_api_route_depends_on_caller():
    """A new endpoint cannot ship without an identity.

    The scope predicate in queries.py is only reached through `Caller`, so a
    route that forgets `who: Caller = Depends(caller)` is a route with no
    authorization at all — and it would look perfectly ordinary in review.

    The finding asked for this by introspecting `app.routes`. It is done over
    the AST instead because CI installs neither fastapi nor psycopg, so the
    importable version would skip there and guarantee nothing. See the module
    docstring.
    """
    routes = _api_routes()
    assert routes, "no /api/ routes found — the AST walk is broken, not the app"
    ungated = [
        f"{method.upper()} {path}"
        for method, path, node in routes
        if not _depends_on_caller(node)
    ]
    assert not ungated, f"route(s) with no identity dependency: {ungated}"


def test_operational_endpoints_stay_outside_the_api_prefix():
    """/healthz, /readyz and /metrics are deliberately ungated, which is only
    safe because the Ingress exposes /api and nothing else. If one of them ever
    moves under /api it becomes an unauthenticated public route, and the test
    above would then be the thing that notices."""
    for node in MAIN_FUNCS.values():
        for _method, path in _route_decorators(node):
            if not path.startswith("/api/"):
                assert path in {"/healthz", "/readyz", "/metrics"}, path
                assert not _depends_on_caller(node), path


def test_response_helpers_are_called_with_their_declared_arity():
    """The repo has no linter and CI cannot import this module, so nothing else
    would catch a call-site left behind by a signature change — and a stale
    `_ok("trips", rows)` is a TypeError that only appears when someone loads
    that one page."""
    for name in ("_ok", "_not_found"):
        fn = MAIN_FUNCS[name]
        expected = len(fn.args.args)
        for call in _calls_named(MAIN_AST, name):
            assert len(call.args) == expected, (
                f"{name}() takes {expected} positional arg(s) but is called with "
                f"{len(call.args)} at line {call.lineno}"
            )


# -------------------------------------- A-201: the unscoped Grafana embed


def test_the_grafana_embed_is_withheld_from_owner():
    """`fc-fleet-overview` has panels with no owner predicate and a `vehicle`
    template variable that is `SELECT vehicle_id FROM vehicles` unfiltered, and
    its datasource connects as the owning role. Framed into a per-owner vehicle
    page, that showed an owner every other owner's open alerts and a picker
    enumerating every vehicle ID — beside an API that answers 404 for those same
    cars.

    Asserted on ordering, not just presence: the role check has to come before
    the iframe in the function, or it is decoration.
    """
    src = APP_JS.read_text(encoding="utf-8")

    frames = [m.start() for m in re.finditer(r"<iframe", src)]
    assert len(frames) == 1, f"expected exactly one iframe in app.js, found {len(frames)}"

    # Scoped to the one function, deliberately: `renderError` also compares
    # state.role to 'owner', and a whole-file search would be satisfied by that
    # unrelated check and prove nothing about the embed.
    body = _js_function(src, "grafanaSection")
    assert "<iframe" in body, "the iframe moved out of grafanaSection"

    guard = re.search(r"state\.role\s*[!=]==\s*'owner'", body)
    assert guard, "no role guard inside grafanaSection"
    frame_at = body.index("<iframe")
    assert guard.start() < frame_at, "the role guard comes after the iframe"

    # The guard must return, so the iframe markup is unreachable for an owner
    # rather than merely hidden with CSS — which `view-source` would undo.
    assert "return" in body[guard.start():frame_at]


def test_the_grafana_nav_link_is_withheld_from_owner():
    """The header link opens the same unscoped dashboard in a new tab, so it is
    the same disclosure by another route. Hidden for the same role.

    Three assertions, because the first one alone was not worth much: reading
    the body of `syncGrafanaNav` proves the *function* is correct and proves
    nothing about whether it runs or whether the class it sets does anything.
    Deleting the call from `route()`, or deleting one line of CSS, re-opened an
    owner's path to the unscoped dashboard with the whole suite green.
    """
    src = APP_JS.read_text(encoding="utf-8")
    assert "data-grafana" in INDEX_HTML.read_text(encoding="utf-8")

    # 1. the function does the right thing
    body = _js_function(src, "syncGrafanaNav")
    assert "data-grafana" in body
    assert re.search(r"state\.role\s*[!=]==\s*'owner'", body)

    # 2. it is actually wired into the one function every view change goes
    #    through — `route()` runs on first paint, on hashchange, and from the
    #    role selector's change handler.
    assert "syncGrafanaNav()" in _js_function(src, "route"), (
        "syncGrafanaNav is never called, so the nav link is never hidden"
    )

    # 3. the class it toggles still hides anything. `.hidden` is shared with the
    #    alert-count pill, so a styling change could plausibly repurpose it.
    styles = STYLES_CSS.read_text(encoding="utf-8")
    assert re.search(r"\.hidden\s*\{[^}]*display:\s*none", styles), (
        ".hidden no longer resolves to display:none, so toggling it hides nothing"
    )


def test_the_browser_side_role_gate_matches_the_servers_scoped_roles():
    """`'owner'` in app.js is a second, hand-maintained copy of SCOPED_ROLES.

    The browser gate and the server's scope rule have to name the same set. Add
    a scoped role in P3 — a read-only `viewer`, say — and `identity.py` learns
    about it while `app.js` does not, which silently re-opens this disclosure for
    the new role: `state.role === 'owner'` is false for a `viewer`, so the
    unscoped dashboard renders again.

    Pinning the duplication is the cheap fix available inside this slice. The
    better one is for `/api/v1/summary` to return `whole_fleet` and the UI to
    gate on that, deleting the duplicate entirely — but that is an API-contract
    change and belongs to whoever owns that decision, not to a test.
    """
    src = APP_JS.read_text(encoding="utf-8")
    literals = set(re.findall(r"state\.role\s*[!=]==\s*'([a-z_]+)'", src))
    assert literals, "no role comparison found in app.js at all"
    assert literals == set(identity.SCOPED_ROLES), (
        f"app.js gates on {sorted(literals)} but the server scopes "
        f"{sorted(identity.SCOPED_ROLES)}; a role in one and not the other is "
        "either a disclosure or a dead control"
    )


# ------------------------------------------------------------- A-209: the CSP

CSP_RE = re.compile(r'add_header\s+Content-Security-Policy\s+"([^"]+)"')


def _csp_values(path: Path) -> list[str]:
    return CSP_RE.findall(path.read_text(encoding="utf-8"))


def _app_policy(path: Path) -> str:
    """The policy that applies to this app's own HTML and assets."""
    full = [p for p in _csp_values(path) if "script-src" in p]
    assert len(full) == 1, f"{path.name}: expected one app CSP, found {len(full)}"
    return full[0]


@pytest.mark.parametrize("path", [UI_NGINX, GATEWAY_NGINX], ids=["web-ui", "gateway"])
def test_both_configs_send_a_csp_and_refuse_to_be_framed(path):
    """With no CSP, `esc()` in app.js was the single and total XSS mitigation,
    with no defence in depth for the day a new template forgets it. And the
    absent X-Frame-Options was justified by reasoning that runs backwards — the
    header governs whether *this* page may be framed by others, not whether it
    may frame something — so the UI was framable by any origin, a clickjacking
    target for the one write this app makes.
    """
    text = path.read_text(encoding="utf-8")
    policy = _app_policy(path)

    assert "default-src 'self'" in policy
    assert "frame-ancestors 'self'" in policy
    assert "base-uri 'none'" in policy
    assert "form-action 'none'" in policy
    assert re.search(r'add_header\s+X-Frame-Options\s+"SAMEORIGIN"', text)
    assert "server_tokens off" in text


def test_the_two_configs_cannot_drift_apart():
    """The gateway exists only because Stage 0 has no ingress controller; it is
    supposed to be the same origin to the browser either way. Two different
    content policies would make a bug reproducible in one environment and not
    the other, which is the failure mode this repo's no-environment-branching
    rule exists to avoid."""
    assert _app_policy(UI_NGINX) == _app_policy(GATEWAY_NGINX)


def test_the_csp_admits_everything_the_app_actually_loads():
    """The verification step for A-209, mechanised so it stays true.

    Each clause is checked against the thing in `public/` that needs it, so
    deleting a source from the policy fails here rather than in a browser, and
    adding a construct the policy forbids fails here too.
    """
    policy = _app_policy(UI_NGINX)
    index = INDEX_HTML.read_text(encoding="utf-8")
    app_js = APP_JS.read_text(encoding="utf-8")
    css = STYLES_CSS.read_text(encoding="utf-8")

    # img-src needs `data:` for the inline SVG favicon, and nothing else.
    assert re.search(r'<link[^>]+rel="icon"[^>]+href="data:image/svg\+xml', index)
    assert "img-src 'self' data:" in policy

    # style-src needs 'unsafe-inline' for the gauge bars' style="width:…%" and
    # the handful of layout attributes beside them.
    assert re.search(r'style="width:\$\{', app_js)
    assert "style-src 'self' 'unsafe-inline'" in policy

    # script-src must NOT need it: the only script is external, and there are no
    # inline handlers. This is the half of the policy that does the work.
    assert re.search(r'<script src="app\.js"></script>', index)
    assert not re.search(r"<script(?![^>]*\bsrc=)[^>]*>", index.replace("<script src=", "<script_ok src=")), (
        "an inline <script> would need 'unsafe-inline' in script-src, which defeats the CSP"
    )
    assert not re.search(r"\son(click|load|error|change)=", app_js + index)
    script_src = re.search(r"script-src ([^;]+)", policy).group(1)
    assert "'unsafe-inline'" not in script_src
    assert "'unsafe-eval'" not in script_src

    # default-src 'self' covers connect-src, so every fetch must be relative.
    assert "const API = '/api/v1'" in app_js
    assert not re.search(r"fetch\(\s*['\"]https?://", app_js)

    # No external origin anywhere, which is what makes 'self' sufficient — the
    # namespace is default-deny egress, so a CDN reference would hang anyway.
    assert not re.search(r"url\(\s*['\"]?https?://", css)
    assert "@import" not in css

    # frame-src 'self' for the Grafana panel, which is same-origin behind one
    # ingress.
    assert "frame-src 'self'" in policy
    assert 'src="/grafana/' in app_js


def test_the_grafana_proxy_does_not_get_the_app_csp():
    """Compose-only hazard, and the reason that file has a second policy.

    In the cluster the Ingress sends /grafana straight to the Grafana Service,
    so our headers never touch it. In Compose the gateway proxies it, and an
    `add_header` at server level applies to proxied responses too — so the app's
    `script-src 'self'` would land on Grafana's own index.html, whose bootstrap
    is an inline <script> (nonced only when Grafana's own CSP setting is on,
    which ours is not). The browser would block it and the embedded panel would
    render as an empty frame: a CSP that breaks the feature it protects.

    Grafana therefore gets only the framing directive — which it needs, because
    GF_SECURITY_ALLOW_EMBEDDING strips its framing protection for every origin.
    """
    text = GATEWAY_NGINX.read_text(encoding="utf-8")
    grafana_block = re.search(r"location /grafana/ \{(.*?)\n    \}", text, re.S)
    assert grafana_block, "could not find the /grafana/ location block"
    body = grafana_block.group(1)

    policies = CSP_RE.findall(body)
    assert policies == ["frame-ancestors 'self'"], policies
    # nginx's add_header inheritance is all-or-nothing per level, so this block
    # having any add_header at all is what discards the server-level set. If the
    # headers it still wants were dropped, that would be a silent regression.
    assert 'X-Content-Type-Options "nosniff"' in body
    assert 'X-Frame-Options "SAMEORIGIN"' in body
