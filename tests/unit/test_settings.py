"""Fail-safe defaults for the two identity escape hatches.

`INGEST_ALLOW_INSECURE_IDENTITY=true` makes ingest trust the `vehicle_id` in a
request's own body when no client certificate is present. It is a documented
Stage 0 tradeoff (TECHNICAL_PLAN §16) that P2 removes, and Compose sets it
deliberately — but the *default* has to be False, so that a manifest which
forgets to mention it, or a new environment nobody has written yet, fails
closed rather than open.

fleet-api's analogue has had this guard since `test_fleet_scope.py`; ingest's
did not, which is the gap A-013 names. These need only `pydantic-settings`,
which arrives with `fc_common`, so they run in every environment including the
minimal CI one.
"""

from conftest import import_service

ingest_settings = import_service("ingest-api", "app.settings").settings


def test_insecure_identity_defaults_false():
    """The one-line guard A-013 asked for.

    If this ever flips, every unauthenticated POST is accepted with whatever
    identity it claims for itself, and nothing else in the suite notices.
    """
    assert ingest_settings.allow_insecure_identity is False


def test_the_api_binds_loopback_by_default():
    """"Reachable only via Envoy" is a property of the network namespace.

    Compose overrides this to 0.0.0.0 because it has no sidecar yet; the
    default has to be the safe one, or a pod without the sidecar silently
    exposes an unauthenticated write path on the pod network.
    """
    assert ingest_settings.host == "127.0.0.1"


def test_the_body_cap_cannot_exceed_what_nats_will_accept():
    """1 MiB is NATS' own max_payload default.

    Anything larger is accepted, parsed, and then guaranteed to fail at
    publish, so raising this without raising max_payload would turn a clean
    413 into a 503 retry loop.
    """
    assert ingest_settings.max_body_bytes <= 1024 * 1024
