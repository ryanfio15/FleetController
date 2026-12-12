from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="PROCESSOR_", extra="ignore")

    nats_url: str = "nats://nats:4222"
    stream_name: str = "TELEMETRY"
    subject_filter: str = "TELEMETRY.*"
    durable_name: str = "processor"

    # Where a batch goes when it can never succeed. Declared by ingest-api
    # alongside TELEMETRY (§6.2); the processor only publishes to it.
    dlq_subject: str = "TELEMETRY_DLQ"

    # One durable pull consumer shared by every replica, so KEDA can scale this
    # deployment 1..6 and each message is still processed exactly once (§6.2).
    # A pull fetch returns when it has `fetch_batch` messages OR the timeout
    # expires, so the timeout is the latency ceiling at low throughput: at 3
    # cars the batch never fills, and a 5 s timeout alone blew the 5 s
    # end-to-end SLO. Keep the batch large for throughput at 50 cars (where it
    # fills in well under a second) and the timeout short for latency at 3.
    fetch_batch: int = 100
    fetch_timeout_seconds: float = 1.0
    ack_wait_seconds: int = 30
    max_ack_pending: int = 2000

    # A-101. This was 5, which at a flat 5 s nak delay gave a batch about 20-25
    # seconds of total retry budget before JetStream stopped delivering it
    # forever. Any TimescaleDB restart — image pull, OOM at the 4Gi limit, node
    # drain, PVC remount — exceeds that, and so does a cold start where the
    # migrate Job has not finished and `readings` does not exist yet. The budget
    # has to outlast an infrastructure outage, not a statement.
    #
    # `max_deliver` is now the backstop for *infra* retries only: a payload that
    # can never succeed is terminated on its first delivery via the DLQ, so it
    # never consumes this budget.
    #
    # The budget is ~8 hours, not the ~16.6 h a naive sum of the backoff gives.
    # `ack_wait_seconds` (30) is shorter than the backoff ceiling (60), so past
    # the fourth delivery a redelivery is triggered by ack-wait expiry rather
    # than by the nak delay, and the effective cost per delivery is ~30 s. In
    # practice the binding limit is tighter still: the stream's `max_bytes`
    # fills in ~4 h at 50 cars, so bytes, not deliveries and not `max_age`,
    # is what ends the retry.
    max_deliver: int = 1000

    # Exponential backoff ceiling for the infra-error nak. Doubles from 1 s.
    infra_backoff_max_seconds: float = 60.0

    # A-112's keepalive is driven off `ack_wait_seconds` directly — the risk is
    # wall-clock, not message count — so there is no separate knob here. See
    # `_extend_ack_deadlines` in main.py.

    # Required, with no default (A-210, as fleet-api already does). It used to
    # default to `postgresql://fleet:devpassword@timescaledb:5432/fleet`, which
    # became a worse failure the moment the privilege split existed: a manifest
    # that forgets `PROCESSOR_DB_DSN` would silently connect as the **superuser
    # and table owner**, with the stack's de facto password, and work — so the
    # component downstream of untrusted device input would quietly regain
    # DROP/TRUNCATE on every table and nothing would fail to draw attention to
    # it. Absent configuration must now refuse to start.
    db_dsn: str
    db_pool_min: int = 1

    # 2, not 4. This wave gave the lag gauge an honest value and raised
    # `max_deliver`, which together make a KEDA scale-up to 6 replicas
    # reachable on the first database restart rather than only under sustained
    # load. At 4 that is 24 of TimescaleDB's 50 connections from this
    # deployment alone, and fleet-api's pool went 4 -> 10 in the same wave, so
    # 36/50 before Grafana or pg-backup connect. The rollup takes one short
    # checkout per statement and `handle()` one per batch, so 2 per replica is
    # ample; raising it again needs the connection budget recomputed.
    db_pool_max: int = 2

    # How long each attempt to reach the database waits before backing off.
    # Deliberately short: `_wait_for_database` retries forever, so this is the
    # granularity of the retry loop, not a deadline on the database appearing.
    db_connect_timeout_seconds: float = 10.0

    metrics_port: int = 9100


settings = Settings()
