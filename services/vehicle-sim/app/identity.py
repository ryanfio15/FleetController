"""Device identity and credentials, on the device side.

The mirror of `services/ingest-api/app/identity.py`: that module is the only
place allowed to decide who a device *is*, and this one is the only place
allowed to decide what a device *claims to be*. Keeping both small and free of
heavy imports is what makes the pair unit-testable without a running stack.

One invariant holds everywhere, and everything else follows from it:

    pod name == hostname == certificate CN == vehicle_id
"""

import atexit
import hashlib
import logging
import os
import socket
import ssl
import time
from pathlib import Path

from app.settings import settings

# Deliberately `logging.getLogger`, not `fc_common.logging.setup`: this module is
# imported before main.py installs the JSON handler, and calling setup() here
# would clear root's handlers as an import side effect. Lines logged through this
# logger still get the JSON formatter, because main.py installs it on root.
log = logging.getLogger("vehicle-sim.identity")

# The ordinal this process holds, so refresh_claim() can renew the lease without
# the caller having to carry the path around. None until a claim is made, and
# None forever on the Kubernetes path where the identity is injected.
_claimed_path: Path | None = None


class LeaseLost(RuntimeError):
    """This process's ordinal was legitimately reaped by another sim.

    Raised from refresh_claim(). It is deliberately fatal: two sims publishing
    as one vehicle_id is the one failure the ordinal mechanism exists to
    prevent, and it is invisible downstream — ingest answers 202 to both, the
    readings_pk index quietly absorbs whichever rows collide, and the only
    symptom is a fleet that is smaller than it should be for reasons that point
    somewhere else. With `restart: unless-stopped` on the Compose service and a
    StatefulSet in the cluster, dying here means one log line and one restart
    that re-resolves identity from scratch.
    """


def _claim_file(claims: Path, ordinal: int) -> Path:
    return claims / f"sim-car-{ordinal}.claim"


def _me() -> tuple[str, int]:
    """This process's claim identity: hostname plus pid."""
    return socket.gethostname(), os.getpid()


def _claim_body() -> str:
    return f"{socket.gethostname()}\n{os.getpid()}\n{time.time()}\n"


def _write_claim(fd: int) -> None:
    """Record who holds the lease and when it was taken.

    Three lines, and each one earns its place:

    * **hostname** is what lets a *restarted* container find its own ordinal
      again instead of taking the next free one;
    * **pid** is what lets refresh_claim() notice that the claim is no longer
      ours. Hostname alone cannot: a restarted container reuses its hostname by
      design, so "the recorded hostname is mine" is true both for the ordinal we
      still hold and for one a sibling process with the same hostname has taken
      from under us;
    * **timestamp** is advisory only — staleness is judged from mtime, which
      os.utime refreshes without rewriting the file.
    """
    with os.fdopen(fd, "w") as handle:
        handle.write(_claim_body())


def _rewrite_claim(path: Path) -> None:
    """Stamp an existing claim as ours, used when pass 1 reuses one.

    Not atomic, and it does not need to be: pass 1 only reaches here for a
    claim already recording this hostname. What it does guarantee is that the
    recorded pid is *this* process's, so refresh_claim() has something true to
    compare against — and, if a same-hostname sibling is still running on that
    ordinal, that the sibling's next refresh fails loudly instead of the two of
    us sharing a vehicle_id in silence.
    """
    try:
        path.write_text(_claim_body())
    except OSError:
        log.warning("could not restamp claim", extra={"vehicle_id": path.stem})


def _claim_owner(path: Path) -> str | None:
    """The hostname recorded in a claim, or None if it cannot be read."""
    holder = _claim_holder(path)
    return holder[0] if holder else None


def _claim_holder(path: Path) -> tuple[str, int] | None:
    """The (hostname, pid) recorded in a claim, or None if unreadable.

    A claim written before the pid line existed, or half-written, reads as
    pid -1 rather than as unreadable: the hostname is the part pass 1 needs, and
    refusing to parse would make an old identity volume look like a free one.
    """
    try:
        lines = path.read_text().split("\n")
    except OSError:
        return None
    hostname = lines[0].strip() if lines else ""
    if not hostname:
        return None
    try:
        pid = int(lines[1].strip())
    except (IndexError, ValueError):
        pid = -1
    return hostname, pid


def _is_stale(path: Path) -> bool:
    """True when nobody has refreshed this lease for 3 x lease_seconds.

    Three missed refreshes rather than one: the holder renews once per batch, so
    a single slow batch, a paused container or a clock wobble must not be enough
    to have its identity stolen out from under it.
    """
    try:
        age = time.time() - os.path.getmtime(path)
    except FileNotFoundError:
        # Released between the failed O_EXCL and this check — go and take it.
        return True
    except OSError:
        return False
    return age > 3 * settings.lease_seconds


def _try_create(path: Path) -> int | None:
    """Atomically create the claim, or None if someone else holds it."""
    try:
        return os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
    except FileExistsError:
        return None


def _take(path: Path, fd: int) -> str:
    global _claimed_path
    _write_claim(fd)
    _claimed_path = path
    atexit.register(path.unlink, missing_ok=True)
    return path.stem


def refresh_claim() -> None:
    """Renew this sim's lease. Called once per batch from the sample loop.

    Driven from the *sampling* side on purpose: sampling continues through an
    ingest or NATS outage, so a car that is buffering rather than sending still
    holds its identity. Driving it from the forward loop would hand the ordinal
    away mid-outage, which is exactly when two sims claiming one vehicle_id
    would be hardest to diagnose.

    **Verifies before it renews**, which is the half a lease needs and a
    tombstone did not. A blind `os.utime` creates a state the tombstone could
    not reach: this sim is paused, swapped out or stalled for more than
    3 x lease_seconds (a laptop suspend, a `docker compose pause`, a long IO
    stall), another sim legitimately reaps the ordinal, and then this one wakes
    up and goes on refreshing a claim it no longer owns. Both publish as the
    same vehicle_id, ingest answers 202 to both, and the readings_pk index
    absorbs the collisions — so the loss is silent and `verify` reports a
    shrunken fleet, pointing at the wrong cause.

    Reading the claim back closes that, and it closes the same hole for the
    hostname-uniqueness assumption below: two bare `python -m app.main`
    processes sharing an identity_dir now produce one ERROR and one exit instead
    of two cars quietly answering to one name.
    """
    if _claimed_path is None:
        return

    holder = _claim_holder(_claimed_path)
    if holder is not None and holder != _me():
        hostname, pid = holder
        log.error(
            "identity lease lost: this ordinal now belongs to another sim",
            extra={
                "vehicle_id": _claimed_path.stem,
                "held_by_host": hostname,
                "held_by_pid": pid,
                "my_host": _me()[0],
                "my_pid": _me()[1],
                "lease_seconds": settings.lease_seconds,
            },
        )
        raise LeaseLost(
            f"{_claimed_path.stem} was reclaimed by {hostname}/{pid}; this "
            f"process ({_me()[0]}/{_me()[1]}) must not keep publishing as it. "
            "Most likely this sim was paused or stalled for longer than "
            f"{3 * settings.lease_seconds:.0f}s and its lease expired."
        )

    try:
        os.utime(_claimed_path, None)
    except OSError:
        # The volume went away, or the file was reaped without being replaced.
        # Neither is someone else holding our ordinal, so this is not fatal;
        # the next startup re-resolves identity from scratch.
        log.warning(
            "could not refresh identity lease",
            extra={"vehicle_id": _claimed_path.stem},
        )


def resolve_vehicle_id() -> str:
    """Return this sim's vehicle_id, claiming an ordinal if it wasn't given one.

    Under Kubernetes vehicle-sim is a StatefulSet (plan §G7) named `sim-car`, so
    its pods are `sim-car-0`..`sim-car-N` and the identity arrives as
    SIM_VEHICLE_ID from a plain `fieldRef: metadata.name`. That is why the IDs
    are unpadded `sim-car-0` and not `sim-car-00`: cert-manager-csi-driver
    templates each pod's certificate CN from `${POD_NAME}`, and an ID that
    needed reformatting to match would be an ID that could disagree with its
    own certificate.

    The branch below is the Compose path only. Scaled Compose replicas are
    identical and get hex hostnames, so identity has to come from outside the
    container: each sim atomically claims the lowest free ordinal by creating
    sim-car-N.claim with O_EXCL on a shared volume. It emulates the StatefulSet
    ordinals rather than competing with them.

    The claim is a **lease**, in two passes:

      1. reuse the claim already recorded against this hostname, so a restarted
         container keeps its identity (and therefore keeps matching the
         certificate CN that plan §16 step 4 will mount per vehicle);
      2. take the lowest ordinal that is either free or whose lease has
         expired — a SIGKILL, OOM-kill or host crash never runs atexit, and
         before this that leaked the ordinal until someone deleted the identity
         volume.

    Pass 2 reaps by unlinking and then re-creating with O_EXCL, falling through
    to the next ordinal if that create loses: two sims reaping the same corpse
    must not both conclude they own it.

    One assumption is now load-bearing and was not before: **hostnames are
    unique per running sim.** Compose gives every replica its own container ID
    as a hostname and Kubernetes injects SIM_VEHICLE_ID directly, so this holds
    in both environments. It does not hold for two bare `python -m app.main`
    processes on one laptop sharing an identity_dir — there, pass 1 hands both
    the same ordinal, so set SIM_VEHICLE_ID when debugging natively.

    That assumption is acceptable because its failure is **loud**, not because
    it is documented: the second process restamps the claim with its own pid, so
    the first one's next refresh_claim() raises LeaseLost rather than letting
    two cars answer to one vehicle_id.
    """
    global _claimed_path

    if settings.vehicle_id:
        return settings.vehicle_id

    # Idempotent: a second call in one process must not claim a second ordinal.
    # Pass 1 would hand back the same answer anyway (same hostname), but saying
    # so here makes the identity a property of the process rather than of a
    # directory scan, and keeps the claim count honest.
    if _claimed_path is not None:
        return _claimed_path.stem

    claims = Path(settings.identity_dir)
    claims.mkdir(parents=True, exist_ok=True)

    me = socket.gethostname()

    # --- pass 1: my own ordinal from a previous life -----------------------
    # 0-based, matching StatefulSet ordinals, here and in both loops below.
    for ordinal in range(settings.max_vehicles):
        path = _claim_file(claims, ordinal)
        if path.exists() and _claim_owner(path) == me:
            # Restamp before adopting it, so the recorded pid is this process's.
            # Without this the very first refresh_claim() would read back the
            # *previous* life's pid and correctly conclude the lease is not
            # ours. It is also what makes a same-hostname sibling's next refresh
            # fail loudly rather than silently sharing this vehicle_id.
            _rewrite_claim(path)
            _claimed_path = path
            # Renew immediately: an expired claim we are about to reuse is still
            # reapable by anyone else until its mtime moves.
            refresh_claim()
            atexit.register(path.unlink, missing_ok=True)
            log.info("reclaimed own identity", extra={"vehicle_id": path.stem})
            return path.stem

    # --- pass 2: the lowest free *or expired* ordinal ----------------------
    # One ascending scan, deliberately not "every free ordinal, then every dead
    # one". With max_vehicles at 50 and a 3-car fleet, a separate reaping pass
    # would hand a replacement sim-car-3 while sim-car-1 lay dead — which is
    # exactly the outcome A-303 says must not happen, and an ordinal that plan
    # §16 step 4 has no certificate for.
    for ordinal in range(settings.max_vehicles):
        path = _claim_file(claims, ordinal)

        fd = _try_create(path)
        if fd is not None:
            return _take(path, fd)

        # Claimed. Live leases are left strictly alone.
        if not _is_stale(path):
            continue

        try:
            os.unlink(path)
        except FileNotFoundError:
            # Released between the create and here. Nothing to reap, but the
            # ordinal is free now, so fall through to the retry below.
            pass
        except OSError:
            # Another reaper got there first, or the file is locked. Both mean
            # "not mine"; try the next ordinal.
            continue

        fd = _try_create(path)
        if fd is None:
            # A racing reaper won the re-create. Exactly one of us gets it.
            continue
        log.warning(
            "reclaimed an expired identity lease",
            extra={"vehicle_id": path.stem, "lease_seconds": settings.lease_seconds},
        )
        return _take(path, fd)

    raise RuntimeError(
        f"all {settings.max_vehicles} vehicle identities are claimed and none of "
        f"their leases has expired (a lease goes stale after "
        f"{3 * settings.lease_seconds:.0f}s without a refresh). To run a larger "
        "fleet you must extend the seed in "
        "db/migrations/003_vehicle_ids_ordinal.sql — it inserts sim-car-0..49, "
        "and readings.vehicle_id is a foreign key to vehicles, so an unseeded "
        "vehicle_id is accepted by ingest with 202 and then discarded by the "
        "processor. Raise SIM_MAX_VEHICLES only together with that seed."
    )


def tls_kwargs() -> dict:
    """httpx arguments for presenting the device's client certificate.

    An empty SIM_TLS_CERT means plain HTTP, which is how the Compose stack runs
    until Envoy lands there. Nothing here branches on *which* environment this
    is — only on whether a certificate was supplied (plan §4 rule 2).

    The SSLContext is built here rather than letting httpx assemble one from
    `cert=` and `verify=` paths, because in httpx 0.28 **those two arguments do
    not compose**. Passing `verify=<str>` takes a deprecated path that builds its
    own context, and the `cert=` client certificate is quietly discarded. What
    you get is a sim that logs `mtls: true`, mounts a perfectly good
    certificate, never sends it, and fails the handshake with Envoy's
    TLSV13_ALERT_CERTIFICATE_REQUIRED surfacing as an *empty* error string.
    Every part of that is invisible from the outside, which is why the context
    is explicit and why test_sim_identity.py asserts the chain is loaded into it.
    """
    if not settings.tls_cert:
        return {}

    # cafile=None falls back to the system trust store, which cannot vouch for
    # a private CA — so a missing SIM_TLS_CA fails the handshake rather than
    # trusting the wrong roots.
    context = ssl.create_default_context(cafile=settings.tls_ca or None)
    context.load_cert_chain(settings.tls_cert, settings.tls_key)
    return {"verify": context}


def cert_stamp() -> bytes | None:
    """Content hash of the client certificate.

    Device certs live 24 hours and are renewed in place with 8 hours to spare
    (§7.2). httpx reads the cert once, when the client is constructed, so a sim
    that outlived its certificate would go on presenting the expired one and
    start failing the handshake. Comparing this stamp each batch is what makes
    short-lived certs survive a run longer than a day, rather than being a claim
    that happens to hold for the length of a demo.

    Returns None when there is no certificate to watch, and also when the file
    is briefly unreadable mid-rotation. Callers treat None as "no change", so
    neither case churns the connection.
    """
    if not settings.tls_cert:
        return None
    try:
        return hashlib.sha256(Path(settings.tls_cert).read_bytes()).digest()
    except OSError:
        return None
