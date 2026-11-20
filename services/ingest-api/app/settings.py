from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration arrives as environment variables.

    No `if RUNNING_IN_K8S` branch exists anywhere in this service: Compose and
    Kubernetes differ only in what they put in the environment.
    """

    model_config = SettingsConfigDict(env_prefix="INGEST_", extra="ignore")

    nats_url: str = "nats://nats:4222"
    stream_name: str = "TELEMETRY"
    subject_prefix: str = "TELEMETRY"

    max_readings_per_batch: int = 500

    # Hard cap on the request body, checked against Content-Length before a
    # single byte is awaited and again against what actually arrives. Sized
    # from NATS' own `max_payload` default: anything larger could never be
    # published, so accepting and parsing it is pure waste against a 256Mi
    # container limit. A legitimate 500-reading batch is ~36 KB, so this is 25x
    # headroom.
    max_body_bytes: int = 1024 * 1024

    # Stage 0 has no client certificates, so the vehicle_id in the body is
    # accepted as the identity. P2 flips this to false, at which point identity
    # comes only from the Envoy-supplied client cert CN.
    allow_insecure_identity: bool = False

    # Stream limits, mirrored from TECHNICAL_PLAN §6.2. The 5Gi JetStream PVC
    # is sized against max_bytes with deliberate headroom.
    stream_max_age_seconds: int = 24 * 3600
    stream_max_bytes: int = 4 * 1024**3
    stream_duplicate_window_seconds: int = 120

    # The dead-letter stream from §6.2 ("-> DLQ subject TELEMETRY_DLQ after
    # max_deliver"). ingest declares it; the stream-processor publishes to it.
    # 7 days because a DLQ nobody can read on Monday morning is not a DLQ, and
    # 256 MiB because it shares the 5Gi JetStream PVC with live telemetry.
    dlq_stream_name: str = "TELEMETRY_DLQ"
    dlq_subject: str = "TELEMETRY_DLQ"
    dlq_max_age_seconds: int = 7 * 24 * 3600
    dlq_max_bytes: int = 256 * 1024**2

    retry_after_seconds: int = 5

    # How often the background maintainer re-checks the NATS connection and
    # refreshes the stream gauges. The gauges are the only answer to "how close
    # to max_bytes is the stream", which is what makes `discard: new`
    # backpressure diagnosable rather than merely honest.
    nats_poll_seconds: float = 10.0

    # Floor on the interval between NATS problem log lines. nats-py's own
    # error_cb fires once per reconnect attempt (reconnect_time_wait=1), and
    # since the pod no longer restarts during an outage that would be
    # unbounded in duration. Every occurrence is still counted by
    # ingest_nats_errors_total and each line says how many it stands for.
    nats_error_log_seconds: float = 60.0

    # Bind loopback-only in production: the Envoy sidecar shares this pod's
    # network namespace, so "the API is only reachable via Envoy" becomes a
    # structural fact rather than a convention (§6.1). Compose overrides this
    # to 0.0.0.0 because there is no sidecar yet in Stage 0.
    host: str = "127.0.0.1"
    port: int = 8080


settings = Settings()
