"""The device side of the identity invariant:

    pod name == hostname == certificate CN == vehicle_id

These guard the thing that makes a StatefulSet able to run 50 distinct vehicles
from one pod template. If the padding ever comes back, the vehicle_id stops
matching the CN that cert-manager-csi-driver issues from ${POD_NAME}, ingest
returns 403 for every reading, and nothing else in the suite notices.
"""

import os
import time

import pytest
from conftest import import_service

sim_identity = import_service("vehicle-sim", "app.identity")
settings = sim_identity.settings


@pytest.fixture(autouse=True)
def isolated_settings(tmp_path, monkeypatch):
    """A fresh identity dir and no certificate, unless a test says otherwise."""
    monkeypatch.setattr(settings, "vehicle_id", "")
    monkeypatch.setattr(settings, "identity_dir", str(tmp_path / "identity"))
    monkeypatch.setattr(settings, "max_vehicles", 50)
    monkeypatch.setattr(settings, "lease_seconds", 30.0)
    monkeypatch.setattr(settings, "tls_cert", "")
    monkeypatch.setattr(settings, "tls_key", "")
    monkeypatch.setattr(settings, "tls_ca", "")
    # The ordinal a *process* holds is module state. Clear it between tests so
    # one test's claim is not another's "I already have an identity".
    monkeypatch.setattr(sim_identity, "_claimed_path", None)


@pytest.fixture
def boot(monkeypatch):
    """Resolve an identity as a *fresh sim process* with the given hostname.

    The claim is a lease keyed on hostname, so "three sims" is three hostnames,
    not three calls — Compose gives every replica its own container ID as a
    hostname. Calling resolve_vehicle_id() twice under one hostname models a
    restart, which is a different scenario and has its own test below.
    """

    def _boot(hostname: str) -> str:
        monkeypatch.setattr(sim_identity, "_claimed_path", None)
        monkeypatch.setattr(sim_identity.socket, "gethostname", lambda: hostname)
        return sim_identity.resolve_vehicle_id()

    return _boot


def _claim(name: str):
    return sim_identity.Path(settings.identity_dir) / f"{name}.claim"


def _age(path, seconds: float) -> None:
    """Backdate a claim's mtime, which is where staleness is read from."""
    when = time.time() - seconds
    os.utime(path, (when, when))


# --------------------------------------------------------------- identity --


def test_injected_id_passes_through_untouched(monkeypatch):
    """The Kubernetes path. A StatefulSet sets this from metadata.name."""
    monkeypatch.setattr(settings, "vehicle_id", "sim-car-7")
    assert sim_identity.resolve_vehicle_id() == "sim-car-7"


def test_injected_id_is_not_reformatted(monkeypatch):
    # Nothing may pad, trim or renumber an injected identity: whatever the pod
    # is called is what its certificate says, and the two must agree verbatim.
    monkeypatch.setattr(settings, "vehicle_id", "sim-car-42")
    assert sim_identity.resolve_vehicle_id() == "sim-car-42"


def test_claimed_ids_are_unpadded_and_zero_based():
    """The Compose fallback has to produce the same shape of ID."""
    assert sim_identity.resolve_vehicle_id() == "sim-car-0"


def test_claims_are_exclusive_and_ascend(boot):
    # Three sims sharing one volume must land on three different cars. This is
    # what the StatefulSet gets for free from its ordinals.
    claimed = [boot("host-a"), boot("host-b"), boot("host-c")]
    assert claimed == ["sim-car-0", "sim-car-1", "sim-car-2"]


def test_resolving_twice_in_one_process_claims_one_ordinal():
    """A second call is the same car, not the next one.

    Nothing in the sim calls this twice today, but an identity that depends on
    how many times it was asked for is not an identity.
    """
    first = sim_identity.resolve_vehicle_id()
    assert sim_identity.resolve_vehicle_id() == first
    claims = sorted(p.name for p in sim_identity.Path(settings.identity_dir).iterdir())
    assert claims == ["sim-car-0.claim"]


def test_exhausting_the_fleet_fails_loudly(boot, monkeypatch):
    monkeypatch.setattr(settings, "max_vehicles", 2)
    assert boot("host-a") == "sim-car-0"
    assert boot("host-b") == "sim-car-1"

    with pytest.raises(RuntimeError, match="claimed") as raised:
        boot("host-c")

    # A-304: the old text told the operator to raise SIM_MAX_VEHICLES, which
    # produces vehicle_ids the 003 seed does not contain — ingest answers 202
    # and the processor then discards every batch on a foreign-key violation.
    # Silent total data loss behind a success code, so the message has to point
    # at the seed, not the cap.
    message = str(raised.value)
    assert "003_vehicle_ids_ordinal.sql" in message
    assert "foreign key" in message


# ------------------------------------------------------------- the lease --


def test_a_restarted_sim_reclaims_its_own_ordinal(boot):
    """Identity has to survive a restart, or it is not identity.

    The day plan §16 step 4 mounts a per-vehicle certificate under Compose,
    taking a *different* ordinal after a restart becomes a CN/vehicle_id
    mismatch and a 403 storm rather than a cosmetic renumbering.
    """
    assert boot("host-a") == "sim-car-0"
    assert boot("host-b") == "sim-car-1"

    # host-a's container restarts: same hostname, fresh process.
    assert boot("host-a") == "sim-car-0"
    # And it did not consume a third ordinal on the way.
    assert not _claim("sim-car-2").exists()


def test_a_killed_sim_holds_its_ordinal_until_the_lease_expires(boot):
    """A fresh claim is never stolen, even with nobody behind it.

    SIGKILL runs no atexit handler, so the file outlives the process. Within
    the lease window that is indistinguishable from a slow batch, and guessing
    wrong means two sims publishing as one vehicle_id.
    """
    assert boot("host-a") == "sim-car-0"
    assert boot("host-b") == "sim-car-1"  # not sim-car-0


def test_an_expired_lease_is_reclaimed_by_the_next_sim(boot):
    """The defect A-303 names: without this the ordinal leaks forever.

    After k leaks `./fc.sh scale 50` can only place 50-k cars, the last sims
    raise at startup, and with no restart policy the fleet silently runs short.
    """
    assert boot("host-a") == "sim-car-0"
    _age(_claim("sim-car-0"), 3 * settings.lease_seconds + 10)

    # The replacement must take the *dead* ordinal, not sim-car-1.
    assert boot("host-b") == "sim-car-0"
    assert not _claim("sim-car-1").exists()
    # And the file now belongs to its new holder.
    assert sim_identity._claim_owner(_claim("sim-car-0")) == "host-b"


def test_a_lease_one_refresh_overdue_is_still_held(boot):
    """Three missed refreshes, not one.

    The holder renews once per batch; a single slow batch, a paused container
    or a clock wobble must not be enough to have its identity taken.
    """
    assert boot("host-a") == "sim-car-0"
    _age(_claim("sim-car-0"), settings.lease_seconds + 1)
    assert boot("host-b") == "sim-car-1"


def test_refresh_claim_keeps_the_lease_alive(boot):
    assert boot("host-a") == "sim-car-0"
    _age(_claim("sim-car-0"), 3 * settings.lease_seconds + 10)
    assert sim_identity._is_stale(_claim("sim-car-0"))

    sim_identity.refresh_claim()

    assert not sim_identity._is_stale(_claim("sim-car-0"))
    # Which means a new sim gets the next ordinal, not this one.
    assert boot("host-b") == "sim-car-1"


def test_a_stolen_lease_is_detected_rather_than_refreshed(boot, monkeypatch):
    """The window a lease opens that a tombstone could not reach.

    A blind `os.utime` means a sim that was paused, swapped out or stalled for
    more than 3 x lease_seconds wakes up and goes on refreshing a claim another
    sim has legitimately reaped. Both then publish as the same vehicle_id,
    ingest answers 202 to both, `readings_pk` absorbs the collisions, and the
    only visible symptom is a fleet smaller than it should be — pointing at the
    wrong cause. Failing loudly is the whole point: with
    `restart: unless-stopped` this costs one log line and one restart.
    """
    assert boot("host-a") == "sim-car-0"
    stalled = sim_identity._claimed_path

    # host-a stalls past its lease; host-b legitimately reaps the ordinal.
    _age(_claim("sim-car-0"), 3 * settings.lease_seconds + 10)
    assert boot("host-b") == "sim-car-0"

    # host-a wakes up. Its next refresh must refuse, not renew.
    monkeypatch.setattr(sim_identity, "_claimed_path", stalled)
    monkeypatch.setattr(sim_identity.socket, "gethostname", lambda: "host-a")
    with pytest.raises(sim_identity.LeaseLost) as raised:
        sim_identity.refresh_claim()

    message = str(raised.value)
    assert "sim-car-0" in message
    assert "host-b" in message, "the error must name who holds it now"


def test_two_processes_on_one_hostname_fail_loudly(monkeypatch, tmp_path):
    """The hostname-uniqueness assumption, as a test rather than a paragraph.

    Two bare `python -m app.main` processes sharing an identity_dir both match
    pass 1 and both get sim-car-0. That is acceptable as an assumption only
    because its failure is loud: the second process restamps the claim with its
    own pid, so the first one's next refresh raises instead of letting two cars
    answer to one name.
    """
    monkeypatch.setattr(sim_identity.socket, "gethostname", lambda: "same-host")

    # Process A resolves and holds sim-car-0.
    monkeypatch.setattr(sim_identity, "_claimed_path", None)
    monkeypatch.setattr(sim_identity.os, "getpid", lambda: 4001)
    assert sim_identity.resolve_vehicle_id() == "sim-car-0"
    process_a_path = sim_identity._claimed_path

    # Process B, same hostname, different pid: pass 1 hands it the same ordinal.
    monkeypatch.setattr(sim_identity, "_claimed_path", None)
    monkeypatch.setattr(sim_identity.os, "getpid", lambda: 4002)
    assert sim_identity.resolve_vehicle_id() == "sim-car-0"
    # B's own refresh is fine — it restamped the claim as its own.
    sim_identity.refresh_claim()

    # A's next refresh must not silently renew a claim B now owns.
    monkeypatch.setattr(sim_identity, "_claimed_path", process_a_path)
    monkeypatch.setattr(sim_identity.os, "getpid", lambda: 4001)
    with pytest.raises(sim_identity.LeaseLost):
        sim_identity.refresh_claim()


def test_a_restart_refreshes_its_own_reclaimed_lease_without_raising(boot):
    """The restamp must not make a legitimate restart look like theft.

    A restarted container reuses its hostname but gets a new pid, so pass 1 has
    to rewrite the claim as it adopts it. Without that, the very first refresh
    after a restart would read back the previous life's pid and exit.
    """
    assert boot("host-a") == "sim-car-0"
    assert boot("host-a") == "sim-car-0"  # restart, same hostname, new process
    sim_identity.refresh_claim()  # must not raise
    assert sim_identity._claim_holder(_claim("sim-car-0")) == sim_identity._me()


def test_a_claim_predating_the_pid_line_is_still_reclaimable(monkeypatch):
    """An identity volume written by the previous build must not read as free."""
    claims = sim_identity.Path(settings.identity_dir)
    claims.mkdir(parents=True, exist_ok=True)
    (claims / "sim-car-0.claim").write_text("host-a\n1760000000.0\n")

    monkeypatch.setattr(sim_identity.socket, "gethostname", lambda: "host-a")
    assert sim_identity._claim_holder(_claim("sim-car-0")) == ("host-a", -1)
    # Pass 1 matches on hostname, restamps, and the lease is ours again.
    assert sim_identity.resolve_vehicle_id() == "sim-car-0"
    sim_identity.refresh_claim()  # must not raise


def test_an_unreadable_claim_is_not_treated_as_theft(boot, monkeypatch):
    """A vanished file is not another sim holding our ordinal.

    Exiting on a transient filesystem problem would turn a volume hiccup into a
    restart loop, so only a *successful read showing a different holder* is
    fatal.
    """
    assert boot("host-a") == "sim-car-0"
    _claim("sim-car-0").unlink()
    sim_identity.refresh_claim()  # warns, does not raise


def test_refresh_claim_is_a_no_op_on_the_kubernetes_path(monkeypatch):
    """SIM_VEHICLE_ID is injected, nothing is claimed, nothing to renew."""
    monkeypatch.setattr(settings, "vehicle_id", "sim-car-7")
    assert sim_identity.resolve_vehicle_id() == "sim-car-7"
    assert sim_identity._claimed_path is None
    sim_identity.refresh_claim()  # must not raise


def test_two_reapers_cannot_both_win_the_same_corpse(boot, monkeypatch):
    """The O_EXCL re-create after the unlink is load-bearing.

    Both reapers agree the lease is dead and both unlink; only the one whose
    create wins may use the ordinal. The loser moving on to the next ordinal
    (rather than assuming success) is what keeps the claim exclusive, so this
    stubs the create to lose exactly once.
    """
    assert boot("host-a") == "sim-car-0"
    assert boot("host-b") == "sim-car-1"
    for name in ("sim-car-0", "sim-car-1"):
        _age(_claim(name), 3 * settings.lease_seconds + 10)

    real_create = sim_identity._try_create
    lost = []

    def create_losing_the_first_reap(path):
        fd = real_create(path)
        if fd is not None and not lost:
            # Model the other reaper having re-created it a moment earlier:
            # hand back the same "someone else holds it" answer O_EXCL would.
            os.close(fd)
            lost.append(path)
            return None
        return fd

    monkeypatch.setattr(sim_identity, "_try_create", create_losing_the_first_reap)

    # Nothing is free, so both ordinals go down the reap path. host-c loses the
    # re-create on sim-car-0 and must move on rather than assume it won.
    assert boot("host-c") == "sim-car-1"
    assert lost == [_claim("sim-car-0")]


def test_a_claim_records_its_holder_and_a_timestamp():
    """Three lines, each load-bearing.

    The hostname is what makes a restart reclaimable; the pid is what lets
    refresh_claim() notice the claim is no longer ours (hostname alone cannot —
    a restart reuses it by design); the timestamp is advisory, since staleness
    is read from mtime.
    """
    before = time.time()
    assert sim_identity.resolve_vehicle_id() == "sim-car-0"

    hostname, pid, stamp = _claim("sim-car-0").read_text().split("\n")[:3]
    assert hostname == sim_identity.socket.gethostname()
    assert int(pid) == os.getpid()
    assert before <= float(stamp) <= time.time()
    assert sim_identity._claim_holder(_claim("sim-car-0")) == sim_identity._me()


# ------------------------------------------------------------ credentials --


def test_no_certificate_means_plain_http():
    # The Compose stack runs this way until Envoy lands there. An empty dict is
    # how the sim stays identical in both environments (plan §4 rule 2).
    assert sim_identity.tls_kwargs() == {}
    assert sim_identity.cert_stamp() is None


class _RecordingContext:
    """Stands in for an ssl.SSLContext so no real keypair is needed here."""

    def __init__(self):
        self.chain = None

    def load_cert_chain(self, certfile, keyfile):
        self.chain = (certfile, keyfile)


@pytest.fixture
def recorded(monkeypatch):
    """Capture what gets built, without needing a PEM on disk."""
    calls = {}

    def fake_create_default_context(cafile=None):
        calls["cafile"] = cafile
        calls["context"] = _RecordingContext()
        return calls["context"]

    monkeypatch.setattr(
        sim_identity.ssl, "create_default_context", fake_create_default_context
    )
    return calls


def test_client_certificate_is_loaded_into_the_context(recorded, monkeypatch):
    """The regression guard for the bug that cost an afternoon.

    httpx 0.28's `cert=` and `verify=<str>` do not compose: the client
    certificate is silently dropped. A sim in that state logs mtls: true, has a
    valid certificate mounted, and still fails the handshake with an empty
    error message. So the assertion that matters is not the shape of the httpx
    call — it is that the chain actually reaches the context being handed over.
    """
    monkeypatch.setattr(settings, "tls_cert", "/tls/tls.crt")
    monkeypatch.setattr(settings, "tls_key", "/tls/tls.key")
    monkeypatch.setattr(settings, "tls_ca", "/tls/ca.crt")

    kwargs = sim_identity.tls_kwargs()

    assert kwargs["verify"] is recorded["context"]
    assert recorded["context"].chain == ("/tls/tls.crt", "/tls/tls.key")
    # Pinned to the project CA, not the system trust store: no public root
    # should be able to vouch for ingest.
    assert recorded["cafile"] == "/tls/ca.crt"
    # `cert=` must not be passed at all — that is the argument httpx ignores.
    assert "cert" not in kwargs


def test_absent_ca_does_not_fall_back_to_public_roots(recorded, monkeypatch):
    # cafile=None means the system trust store, which cannot vouch for a
    # private CA. Failing the handshake is the correct outcome; quietly
    # trusting every public root would not be.
    monkeypatch.setattr(settings, "tls_cert", "/tls/tls.crt")
    monkeypatch.setattr(settings, "tls_key", "/tls/tls.key")
    monkeypatch.setattr(settings, "tls_ca", "")

    sim_identity.tls_kwargs()
    assert recorded["cafile"] is None


def test_stamp_changes_when_the_certificate_is_renewed(tmp_path, monkeypatch):
    """The 24h cert story only holds if the sim notices the swap (§7.2)."""
    cert = tmp_path / "tls.crt"
    cert.write_bytes(b"-----BEGIN CERTIFICATE-----\nfirst\n")
    monkeypatch.setattr(settings, "tls_cert", str(cert))

    before = sim_identity.cert_stamp()
    assert before is not None

    assert sim_identity.cert_stamp() == before, "an unchanged cert must not churn the client"

    cert.write_bytes(b"-----BEGIN CERTIFICATE-----\nrenewed\n")
    assert sim_identity.cert_stamp() != before


def test_missing_certificate_reads_as_no_change(tmp_path, monkeypatch):
    # cert-manager-csi-driver swaps the file in place; it can be briefly
    # unreadable. None means "no change", so a rotation in progress must not be
    # mistaken for a renewal and reconnect against a half-written file.
    monkeypatch.setattr(settings, "tls_cert", str(tmp_path / "not-there-yet.crt"))
    assert sim_identity.cert_stamp() is None
