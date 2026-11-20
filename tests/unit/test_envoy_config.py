"""Security assertions over deploy/envoy/envoy.yaml.

CI already runs the real Envoy with `--mode validate`, which proves the config
*parses and loads*. It asserts nothing about the config being *secure*: a diff
that sets `require_client_certificate: false`, drops the `transport_socket`, or
widens an admin route from an exact path to a prefix validates perfectly and
serves plaintext, or anonymous clients, or `/quitquitquit`, to the pod network.
That is the single most catastrophic regression available in this system and it
is catchable offline in milliseconds.

`pytest.importorskip("yaml")`: `.github/workflows/ci.yml` installs only
`./libs/fc_common` and `pytest`, and that workflow belongs to another
reviewer's slice, so this file cannot add its own dependency. `pyyaml` belongs
in the `requirements-dev.txt` `test_sim_forwarder.py` names. It is also a
transitive of `uvicorn[standard]`, so these assertions do already run inside
the ingest-api image.
"""

import re
from pathlib import Path

import pytest

yaml = pytest.importorskip("yaml", reason="install requirements-dev.txt (pyyaml)")

ROOT = Path(__file__).resolve().parents[2]
ENVOY = ROOT / "deploy" / "envoy" / "envoy.yaml"
DOCKERFILE = ROOT / "services" / "ingest-api" / "Dockerfile"

HCM = (
    "type.googleapis.com/envoy.extensions.filters.network."
    "http_connection_manager.v3.HttpConnectionManager"
)


@pytest.fixture(scope="module")
def config() -> dict:
    return yaml.safe_load(ENVOY.read_text())


def listener(config: dict, name: str) -> dict:
    for item in config["static_resources"]["listeners"]:
        if item["name"] == name:
            return item
    raise AssertionError(f"no listener named {name!r}")


def hcm(config: dict, listener_name: str) -> dict:
    """The one HttpConnectionManager in a listener's single filter chain."""
    chains = listener(config, listener_name)["filter_chains"]
    assert len(chains) == 1, "a second filter chain would need its own review"
    filters = [
        f for f in chains[0]["filters"] if f["typed_config"]["@type"] == HCM
    ]
    assert len(filters) == 1
    return filters[0]["typed_config"]


def routes(config: dict, listener_name: str) -> list[dict]:
    out = []
    for host in hcm(config, listener_name)["route_config"]["virtual_hosts"]:
        out.extend(host["routes"])
    return out


def cluster(config: dict, name: str) -> dict:
    for item in config["static_resources"]["clusters"]:
        if item["name"] == name:
            return item
    raise AssertionError(f"no cluster named {name!r}")


def json_log_fields(access_log: list) -> dict:
    """The one stdout access logger's JSON field map."""
    assert len(access_log) == 1
    sink = access_log[0]
    assert sink["name"] == "envoy.access_loggers.stdout"
    return sink["typed_config"]["log_format"]["json_format"]


# ------------------------------------------------------------------- mTLS --


def test_the_telemetry_listener_terminates_tls_on_its_filter_chain(config):
    """A listener-level transport_socket is rejected; absent is served plain.

    Envoy fails loudly on the misplaced version and silently on the missing
    one, which is the wrong way round, so assert the shape explicitly.
    """
    chain = listener(config, "telemetry")["filter_chains"][0]
    assert "transport_socket" in chain
    assert chain["transport_socket"]["name"] == "envoy.transport_sockets.tls"


def test_an_anonymous_client_fails_at_the_handshake(config):
    """The line the entire device-identity model rests on.

    A test that only checked for a non-200 would pass against a listener with
    this set to false, because ingest would then answer 403 instead.
    """
    tls = listener(config, "telemetry")["filter_chains"][0]["transport_socket"]
    assert tls["typed_config"]["require_client_certificate"] is True


def test_a_client_supplied_xfcc_header_cannot_be_forged(config):
    """SANITIZE_SET replaces any client-sent header with Envoy's own.

    app/identity.py trusts x-forwarded-client-cert absolutely. Anything other
    than SANITIZE_SET here turns that trust into a forgeable identity claim.
    """
    telemetry = hcm(config, "telemetry")
    assert telemetry["forward_client_cert_details"] == "SANITIZE_SET"
    assert telemetry["set_current_client_cert_details"]["subject"] is True


def test_only_the_project_ca_is_trusted(config):
    tls = listener(config, "telemetry")["filter_chains"][0]["transport_socket"]
    common = tls["typed_config"]["common_tls_context"]
    assert "trusted_ca" in common["validation_context"]
    assert common["tls_params"]["tls_minimum_protocol_version"] == "TLSv1_2"


# ------------------------------------------------- the admin interface --


def test_the_admin_interface_is_loopback_only(config):
    assert config["admin"]["address"]["socket_address"]["address"] == "127.0.0.1"


def test_no_route_reaches_the_admin_cluster_by_prefix(config):
    """A prefix match on envoy_admin exposes /quitquitquit and /drain_listeners.

    `prefix: "/stats"` looks like a harmless generalisation of
    `path: "/stats/prometheus"` and is a remote kill switch for the proxy in
    front of the only write path.
    """
    for listener_name in ("telemetry", "observability"):
        for route in routes(config, listener_name):
            cluster = route["route"].get("cluster")
            if cluster == "envoy_admin":
                assert "path" in route["match"], (
                    f"{listener_name}: admin route must use an exact path match, "
                    f"got {route['match']}"
                )


def test_the_observability_listener_publishes_exactly_two_paths(config):
    matched = {
        tuple(sorted(r["match"].items())): r["route"]["cluster"]
        for r in routes(config, "observability")
    }
    assert matched == {
        (("path", "/metrics"),): "ingest_api",
        (("path", "/stats/prometheus"),): "envoy_admin",
    }


# --------------------------------------------- A-003 / A-011: the edge caps --


def test_the_telemetry_listener_bounds_how_long_a_request_may_take(config):
    """Envoy's defaults here are "unlimited", which is slowloris-shaped.

    A client with any valid certificate could hold connections open
    indefinitely dribbling headers or body against two replicas.
    """
    telemetry = hcm(config, "telemetry")
    assert telemetry["request_timeout"] == "10s"
    assert telemetry["request_headers_timeout"] == "5s"


def test_an_oversized_body_is_stopped_at_the_proxy(config):
    """A-003's other half. NATS' own max_payload is 1 MiB, so a larger body
    could never be published; parsing it in a 256Mi container is pure waste."""
    filters = hcm(config, "telemetry")["http_filters"]
    buffer = [f for f in filters if f["name"] == "envoy.filters.http.buffer"]
    assert len(buffer) == 1, "no body cap on the internet-facing listener"
    assert buffer[0]["typed_config"]["max_request_bytes"] == 1048576


def test_the_router_is_the_last_http_filter(config):
    """Envoy requires it, and a filter ordered after it never runs.

    This is how a body cap silently stops capping anything.
    """
    for listener_name in ("telemetry", "observability"):
        names = [f["name"] for f in hcm(config, listener_name)["http_filters"]]
        assert names[-1] == "envoy.filters.http.router"
        assert names.count("envoy.filters.http.router") == 1


def test_request_headers_are_capped_well_below_envoys_default(config):
    """60 KiB of headers by default; this path needs one DN and one hash."""
    assert hcm(config, "telemetry")["max_request_headers_kb"] == 16


def test_the_per_connection_buffer_is_pinned_to_the_body_cap(config):
    """Stated so a future Envoy default cannot widen it under the Buffer filter."""
    telemetry = listener(config, "telemetry")
    assert telemetry["per_connection_buffer_limit_bytes"] == 1048576
    buffer_filter = [
        f
        for f in hcm(config, "telemetry")["http_filters"]
        if f["name"] == "envoy.filters.http.buffer"
    ][0]
    assert (
        telemetry["per_connection_buffer_limit_bytes"]
        == buffer_filter["typed_config"]["max_request_bytes"]
    )


# ------------------------------------------- B-110: bound the upstream queue --


def test_the_ingest_cluster_bounds_what_can_queue_into_one_uvicorn(config):
    """Envoy's defaults are 1024 pending / 1024 active.

    ingest-api is a single process whose publish awaits up to 5 s, so an
    unbounded queue makes the queue — not the 30s route timeout — set latency,
    and requests get answered to sockets the device abandoned at 10 s.
    """
    thresholds = cluster(config, "ingest_api")["circuit_breakers"]["thresholds"]
    assert len(thresholds) == 1
    default = thresholds[0]
    assert default["priority"] == "DEFAULT"
    assert default["max_pending_requests"] == 32
    # The upstream is HTTP/1.1, so max_connections is the real admitted
    # concurrency; max_requests is the h2 knob and must not drift from it.
    assert default["max_requests"] == 24
    assert default["max_connections"] == 24
    assert default["max_connections"] == default["max_requests"]


def test_the_breaker_leaves_uvicorn_connection_slots_for_its_probes(config):
    """The two numbers live in different files owned by different teams.

    `--limit-concurrency` gates **open connections**, not in-flight requests,
    and over the limit uvicorn answers a bare 503 to every new request —
    including the `exec` loopback probes, which share that budget. Readiness
    then fails in ~15 s, the pod goes NotReady, the NodePort empties and the
    device gets a TCP reset: the A-008 symptom, reached by flood. So Envoy's
    cap must sit below uvicorn's with room for both probes and the scrape.
    """
    cmd = DOCKERFILE.read_text(encoding="utf-8")
    match = re.search(r"INGEST_LIMIT_CONCURRENCY:-(\d+)", cmd)
    assert match, "the ingest-api CMD no longer defaults --limit-concurrency"
    uvicorn_limit = int(match.group(1))

    default = cluster(config, "ingest_api")["circuit_breakers"]["thresholds"][0]
    for knob in ("max_connections", "max_requests"):
        assert default[knob] < uvicorn_limit - 2, (
            f"Envoy {knob}={default[knob]} must be < "
            f"INGEST_LIMIT_CONCURRENCY({uvicorn_limit}) - 2"
        )


# -------------------------- A-011/1: cap concurrent downstream connections --


def test_concurrent_downstream_connections_are_capped(config):
    """Envoy warns about this itself at startup, and the Buffer filter made it
    load-bearing: 1 MiB is held per in-flight request *before* the router, so
    the cluster circuit breaker does not bound that memory at all. Without a
    cap, adding the body cap moved the OOM target from the 256Mi app to the
    192Mi TLS terminator that also serves the metrics listener.
    """
    monitors = config["overload_manager"]["resource_monitors"]
    named = [
        m
        for m in monitors
        if m["name"] == "envoy.resource_monitors.global_downstream_max_connections"
    ]
    assert len(named) == 1, "Envoy names this exact monitor in its startup warning"
    assert named[0]["typed_config"]["max_active_downstream_connections"] == 64


def test_the_connection_cap_still_lets_the_breaker_shed_first(config):
    """Above the breaker, or this becomes the first valve.

    Then shedding happens as a connection refusal rather than a 503 with
    `response_flags: UO`, which is the inverted-ordering defect one layer out.
    """
    cap = config["overload_manager"]["resource_monitors"][0]["typed_config"][
        "max_active_downstream_connections"
    ]
    default = cluster(config, "ingest_api")["circuit_breakers"]["thresholds"][0]
    assert cap > default["max_requests"] + default["max_pending_requests"]


def test_the_worst_case_buffering_fits_the_sidecar_memory_limit(config):
    """The arithmetic that produced 64, encoded so a later bump has to redo it.

    192Mi limit (deploy/k8s/base/ingest.yaml) minus ~50 MiB measured idle RSS
    for this config on v1.32, leaving 25% of the limit as headroom because
    OOMKill is a cliff rather than a slope.

    One memory model: the Buffer filter accumulates into the decoder buffer
    whose high watermark *is* `per_connection_buffer_limit_bytes`, so the two
    1 MiB numbers in this config are the same megabyte rather than two in
    series. The 10% covers TLS session state and the connection and stream
    objects.
    """
    cap = config["overload_manager"]["resource_monitors"][0]["typed_config"][
        "max_active_downstream_connections"
    ]
    body_bytes = [
        f
        for f in hcm(config, "telemetry")["http_filters"]
        if f["name"] == "envoy.filters.http.buffer"
    ][0]["typed_config"]["max_request_bytes"]
    # Same megabyte, from the listener's side. If these ever diverge the
    # per-connection model below stops being one number.
    assert listener(config, "telemetry")["per_connection_buffer_limit_bytes"] == body_bytes

    sidecar_limit_mib = 192
    measured_idle_rss_mib = 50
    per_connection_mib = body_bytes / 1024**2 * 1.1
    worst_case_mib = cap * per_connection_mib

    assert worst_case_mib + measured_idle_rss_mib <= sidecar_limit_mib * 0.75, (
        f"{cap} connections x {per_connection_mib:.2f} MiB = "
        f"{worst_case_mib:.0f} MiB plus {measured_idle_rss_mib} MiB idle "
        f"leaves under 25% headroom in {sidecar_limit_mib}Mi"
    )


def test_idle_connections_are_reaped_so_the_cap_is_not_a_capacity_limit(config):
    """Envoy holds an idle keep-alive connection for an hour by default.

    That would make the connection cap a function of fleet size rather than of
    load: every enrolled device holds a slot permanently, so the cap binds at
    ~61 vehicles instead of acting as a safety limit. Devices reconnect
    transparently, so the only cost is a handshake per minute at worst.
    """
    options = hcm(config, "telemetry")["common_http_protocol_options"]
    assert options["idle_timeout"] == "60s"


def test_the_ingest_route_does_not_retry(config):
    """A retry on upstream overflow amplifies the overload it reacts to.

    The sim already honours 503 + Retry-After with jittered backoff, so the
    retry belongs on the device, where it is counted.
    """
    for route in routes(config, "telemetry"):
        assert "retry_policy" not in route["route"]


# ------------------------------------------ A-012: the device audit trail --


def test_every_telemetry_request_is_logged_with_its_certificate(config):
    """The write boundary is also the only authentication point.

    A successful ingest produced no line anywhere naming the device, so
    "which vehicle sent what, and when" had no answer. The subject comes from
    the verified peer certificate, so the log is authoritative rather than a
    record of the device's claim about itself.
    """
    fields = json_log_fields(hcm(config, "telemetry")["access_log"])
    assert fields["cert_subject"] == "%DOWNSTREAM_PEER_SUBJECT%"
    assert fields["cert_fp"] == "%DOWNSTREAM_PEER_FINGERPRINT_256%"
    for operator in ("%RESPONSE_CODE%", "%RESPONSE_FLAGS%", "%BYTES_RECEIVED%", "%DURATION%"):
        assert operator in fields.values(), f"{operator} missing from the access log"


def test_a_rejected_handshake_is_recorded_at_the_listener(config):
    """A client that fails verification never becomes an HTTP request.

    Without a listener-level log, the §8.1 negative tests ("assert the
    handshake fails") have nothing to assert against but an exit code.
    """
    fields = json_log_fields(listener(config, "telemetry")["access_log"])
    assert fields["tls_failure"] == "%DOWNSTREAM_TRANSPORT_FAILURE_REASON%"
    assert fields["cert_subject"] == "%DOWNSTREAM_PEER_SUBJECT%"


def test_the_access_logs_carry_no_certificate_material(config):
    """An audit trail must not become a place keys or whole certs get copied.

    %DOWNSTREAM_PEER_CERT% is the URL-encoded PEM; it is one plausible edit
    away from the fields that are here, and it does not belong on stdout.
    """
    banned = (
        "%DOWNSTREAM_PEER_CERT%",
        "%DOWNSTREAM_PEER_CERT_V_START%",
        "%DOWNSTREAM_PEER_CERT_V_END%",
        "%UPSTREAM_PEER_CERT%",
    )
    sinks = [
        hcm(config, "telemetry")["access_log"],
        listener(config, "telemetry")["access_log"],
    ]
    for sink in sinks:
        emitted = " ".join(str(v) for v in json_log_fields(sink).values())
        for operator in banned:
            assert operator not in emitted, f"{operator} must not be logged"


def test_the_metrics_listener_is_not_logged(config):
    """A scrape every 15s on two endpoints is ~11.5k lines a day of no value.

    §9's requirement is an audit trail for the write boundary, not for
    Prometheus talking to itself.
    """
    assert "access_log" not in listener(config, "observability")
    assert "access_log" not in hcm(config, "observability")
