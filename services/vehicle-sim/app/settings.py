from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="SIM_", extra="ignore")

    # Identity. Empty means "claim the lowest free ordinal from identity_dir";
    # see resolve_vehicle_id(). Under Kubernetes this is set from the pod name
    # via fieldRef, which is the whole reason the IDs are unpadded.
    vehicle_id: str = ""
    identity_dir: str = "/identity"
    # Coupled to the seed in db/migrations/003_vehicle_ids_ordinal.sql, which
    # inserts sim-car-0..49, and to `replicas` in the overlays. readings has a
    # foreign key to vehicles, so a vehicle_id past the seed is accepted by
    # ingest with 202 and then dropped by the processor. Raise all three or none.
    max_vehicles: int = 50

    # An ordinal claim is a *lease*, not a tombstone: the holder refreshes the
    # claim file's mtime once per batch and a claim unrefreshed for
    # 3 x lease_seconds is reclaimable by a new sim. Without this a SIGKILL,
    # OOM-kill or host crash would leak an ordinal until the identity volume was
    # deleted, and `./fc.sh scale 50` would silently place fewer than 50 cars.
    lease_seconds: float = 30.0

    ingest_url: str = "http://ingest:8080/v1/telemetry"

    # The device's client certificate, mounted by cert-manager-csi-driver in
    # Kubernetes and by a bind mount under Compose. An empty tls_cert means plain
    # HTTP, which is how the Compose stack runs until Envoy lands there. Nothing
    # here branches on *which* environment this is — only on whether a
    # certificate was supplied (plan §4 rule 2).
    tls_cert: str = ""
    tls_key: str = ""
    tls_ca: str = ""

    sample_hz: float = 1.0

    # The batch interval is a hard floor on end-to-end latency: the oldest
    # reading in a batch is already this many seconds old when it is sent. The
    # plan's SLO is 5 s sim-to-visible (§9), so this must stay well under that.
    # Raising it trades freshness for fewer requests, which is the tradeoff a
    # real cellular device makes to save power.
    batch_seconds: float = 2.0

    # Constrained rather than a bare str: model.py matches on these exact names,
    # so `SIM_FAULT=overheating` used to log "injecting fault" and then inject
    # nothing, which sends you debugging the alert rules instead of the spelling.
    # pydantic now rejects it at startup, naming the field.
    fault: Literal["none", "overheat", "weak_battery", "dtc", "flatline"] = "none"
    fault_after_seconds: float = 60.0

    # Store-and-forward. A real device loses signal; this is what makes
    # JetStream's "replay after failures" demonstrable (§6.5).
    buffer_max_readings: int = 20_000      # ~30 min at 10 metrics / 1 Hz
    max_readings_per_batch: int = 500
    retry_base_seconds: float = 1.0
    retry_max_seconds: float = 30.0

    # Chunks per flush, which is the knob that sets the **peak offered rate** on
    # recovery. Without any cap the first 202 after an outage resets the backoff
    # and the drain loop fires up to 40 back-to-back 500-reading POSTs per sim;
    # 50 sims x 20,000 buffered readings is a million readings hurled at a
    # just-recovered ingest, which is the fastest route back into 503.
    #
    # **1, on the principle that a device's request rate should be invariant to
    # its backlog.** One POST per batch_seconds whether healthy or recovering,
    # so recovery provisions nothing steady state does not already provision.
    #
    # The arithmetic, because the previous value (4) was not derivable:
    #
    #   offered, 50 sims : 50 / 2 s           =    25 msg/s
    #   per-replica capacity (B2)             =   ~40 msg/s
    #   rows offered     : 1 x 500 / 2 s      =   250 rows/s/sim
    #                                           12,500 rows/s across 50 sims
    #   drain, full 20k buffer: 40 chunks x 2 s =  ~80 s  (B2 measures ~83 s)
    #   drain, a real 30-min outage (18k)     =   ~72 s  (B2: ~75 s)
    #
    # One replica therefore absorbs an entire 50-sim recovery with headroom and
    # KEDA never has to react. At 4 the offered rate was 100 msg/s against that
    # same ~40 msg/s -- 50,000 rows/s, which is to the row B2's **5,000-vehicle**
    # write load presented by a 50-vehicle deployment on every recovery, and not
    # absorbable: an executemany of 500 rows is ~25x a steady batch, so KEDA
    # needs 1-2 minutes to reach 6 replicas while the drain lasts 20 seconds.
    # The stampede was not absorbed, only moved from the device to the broker.
    #
    # Every value from 1 to 40 completes the drain and the ~70 MB total is
    # independent of this number, so slower is strictly safer here; B2 offered 2
    # (~41 s) if 83 s were too slow to demo and ruled out anything past 2.
    # ~75 s is watchable for the §6.5 backfill demo, and it shows the honest
    # steady-state rate rather than a burst the cluster cannot absorb.
    #
    # Cannot touch the §9 latency SLO at any value: the pacing sleep in
    # forward_loop is guarded by `and forwarder.buffer`, so it is unreachable
    # unless there is already a backlog.
    max_batches_per_flush: int = 1

    metrics_port: int = 9101


settings = Settings()
