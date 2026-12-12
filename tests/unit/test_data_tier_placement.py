"""Where the data tier runs, and what the broker lets anyone do to it.

Findings covered: **B-101** (the backup bound on the node it is the backup
for), **B-105** (the buffer on the disk the database is waiting on), **B-111**
(state-1 labelled but never tainted), **B-012** (`Forbid` with no deadline
silently stops every future backup), **B-102** (local-path enforces no
capacity), **B-209** (NATS has no authorization at all), and the
postgres-exporter half of **A-127** / **B-211**.

Also covered, with no finding ID of its own: the **storage-class patch
census** (see `FABRIC_STORAGE_CLAIMS` and the last section of this file). Every
storage claim the fabric overlay renders must name a StorageClass explicitly,
because RKE2 ships no storage provisioner and a claim that names none stays
unbound. This is a drift guard over `deploy/k8s/overlays/fabric/kustomization.yaml`
rather than a filed finding; it is adjacent to B-102 above, which is about
local-path enforcing no capacity *once a claim is bound* — a different failure
on the same StorageClass, and not relabelled here.

Every assertion here is made against the *rendered* fabric overlay rather than
against the base files, because every one of these findings is a property of
the composition: a `nodeSelector` in `overlays/fabric/placement.yaml` patching
a pod template declared in `base/`, or a ConfigMap body that has to survive
kustomize's YAML round-trip. Reading the base alone would have missed all of
B-101, B-105 and B-111, which are exactly where the two halves meet.

**Why a line scanner and not PyYAML.** PyYAML is not installed and this suite
must not install it — `tests/unit/test_fleetctl.py` already renders this
overlay with a scanner for the same reason, and `_pods` below is that idea
extended from `kind`/`name` to pod-template fields. kustomize's output is
regular enough for this to be exact: one resource per document, two-space
indentation throughout, and block sequences rendered with the `-` at the
parent key's own indentation. `test_the_pod_scanner_works` pins that, because
a drift test is only as good as its parser.

The fabric overlay, not kind: the kind overlay needs its gitignored
`secret.env` to render and CI only supplies it in the `manifests` job, so a
kind render here would fail in the `test` job rather than tell anyone anything.
"""

import ast
import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
OVERLAY = ROOT / "deploy" / "k8s" / "overlays" / "fabric"
FLEETCTL = ROOT / "deploy" / "fabric" / "fleetctl.py"
INGEST_SETTINGS = ROOT / "services" / "ingest-api" / "app" / "settings.py"
BASE_KUSTOMIZATION = ROOT / "deploy" / "k8s" / "base" / "kustomization.yaml"
MIGRATIONS = ROOT / "db" / "migrations"

# The taint these tolerations are the other half of. One string, so the
# manifest half and the fleetctl.py half cannot drift apart silently.
STATE_TAINT = ("tier", "state", "NoSchedule")

# The only workloads that may live on the node holding PGDATA. B-101 moved
# pg-backup off it and B-105 moved nats off it; this set is what stops either
# coming back, and what stops a *new* workload joining them.
STATE_TIER_RESIDENTS = {"StatefulSet/timescaledb", "Job/migrate"}

# Every storage claim the fabric overlay renders today. A CENSUS, NOT A
# WHITELIST — the distinction matters and is the opposite of
# STATE_TIER_RESIDENTS above.
#
# STATE_TIER_RESIDENTS exists to keep new entries OUT: a workload appearing on
# the state tier is the regression. This set exists only to prove the scanner
# below is not returning an empty list and passing every assertion vacuously. A
# NEW claim is *expected* to fail `test_the_storage_claim_census_is_complete`,
# and the fix when it does is BOTH halves, in this order:
#
#   1. add the matching storage-class patch to
#      deploy/k8s/overlays/fabric/kustomization.yaml, then
#   2. add the claim's identifier here.
#
# Doing only (2) makes the census green while leaving the workload Pending on
# FABRIC, which is the exact failure this whole section exists to catch. Doing
# only (1) leaves this test red and tells you so.
#
# The identifier shapes are the two shapes a claim can take, see
# `_storage_claims()`: `PersistentVolumeClaim/<name>` for a standalone claim
# document, `StatefulSet/<name>:<template name>` for a volumeClaimTemplate.
# Both of nats's and timescaledb's templates are called `data`, hence the
# otherwise odd-looking `:data` suffix.
FABRIC_STORAGE_CLAIMS = {
    "StatefulSet/nats:data",
    "StatefulSet/timescaledb:data",
    "PersistentVolumeClaim/pg-backup",
    "PersistentVolumeClaim/prometheus-data",
}


# --------------------------------------------------------------------------- #
# Rendering and scanning
# --------------------------------------------------------------------------- #


def _render() -> str:
    proc = subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(OVERLAY)],
        cwd=ROOT, text=True, capture_output=True, timeout=180,
    )
    if proc.returncode != 0:
        pytest.skip(f"kubectl kustomize unavailable: {proc.stderr[:200]}")
    return proc.stdout


_RENDERED: str | None = None


def rendered() -> str:
    """One render shared by every test in this file; it costs about a second."""
    global _RENDERED
    if _RENDERED is None:
        _RENDERED = _render()
    return _RENDERED


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _documents(manifests: str) -> list[tuple[str, str, list[str]]]:
    """`(kind, name, lines)` per document.

    `kind:` and the document's own `metadata:` are the only ones at column 0 —
    a nested kind (a PodTemplate's) is always indented — which is the same
    property test_fleetctl.py's scanner relies on.
    """
    out = []
    for doc in manifests.split("\n---\n"):
        kind = name = None
        in_metadata = False
        lines = doc.splitlines()
        for line in lines:
            if line.startswith("kind: "):
                kind = line[len("kind: "):].strip()
            elif line.startswith("metadata:"):
                in_metadata = True
            elif in_metadata and line.startswith("  name: "):
                name = line[len("  name: "):].strip()
                in_metadata = False
            elif line and not line.startswith((" ", "-", "#")):
                in_metadata = False
        if kind and name:
            out.append((kind, name, lines))
    return out


def _block(lines: list[str], key: str) -> list[str]:
    """The lines nested under the first `key:` mapping, at any depth.

    Returns the child lines with their original indentation. A block sequence
    whose `-` sits at the parent key's own indentation — which is what
    kustomize emits — is included, which is the case `tolerations:` needs.

    A blank line does not end the block. That matters for exactly one caller:
    a `|` block scalar keeps its own blank lines, so breaking on the first one
    truncated `nats.conf` at its third line and made every assertion about the
    broker's permissions pass against a config that was no longer there.
    Termination is decided only by the indentation of non-blank lines.
    """
    for i, line in enumerate(lines):
        if line.strip() == f"{key}:":
            base = _indent(line)
            body: list[str] = []
            for sub in lines[i + 1:]:
                if not sub.strip():
                    body.append(sub)
                    continue
                ind = _indent(sub)
                if ind > base or (ind == base and sub.lstrip().startswith("- ")):
                    body.append(sub)
                else:
                    break
            while body and not body[-1].strip():
                body.pop()
            return body
    return []


def _node_selector_tier(lines: list[str]) -> str | None:
    for sub in _block(lines, "nodeSelector"):
        if sub.strip().startswith("tier:"):
            return sub.split(":", 1)[1].strip()
    return None


def _tolerations(lines: list[str]) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    for sub in _block(lines, "tolerations"):
        text = sub.lstrip()
        if text.startswith("- "):
            entries.append({})
            text = text[2:]
        if entries and ":" in text:
            k, _, v = text.partition(":")
            entries[-1][k.strip()] = v.strip()
    return entries


def _containers(lines: list[str]) -> dict[str, str]:
    """`{container name: its own lines}` for one resource's pod template.

    Needed because kustomize emits a container's keys in alphabetical order,
    so `env:` comes *before* `name:`. Splitting the document on
    "name: postgres-exporter" and reading forward therefore skips exactly the
    block that matters — which is how the first draft of
    `test_the_exporter_holds_no_database_password` passed against the pre-fix
    manifest that did hold the password.
    """
    body = _block(lines, "containers")
    if not body:
        return {}
    base = _indent(body[0])
    entries: list[list[str]] = []
    for line in body:
        if _indent(line) == base and line.lstrip().startswith("- "):
            entries.append([])
        if entries:
            entries[-1].append(line)
    out = {}
    for entry in entries:
        name = next(
            (l.split(":", 1)[1].strip() for l in entry
             if _indent(l) == base + 2 and l.lstrip().startswith("name:")),
            None,
        )
        if name:
            out[name] = "\n".join(entry)
    return out


def _pod_level(lines: list[str]) -> dict[str, str]:
    """The pod spec's own direct children, keyed by name, values as raw text.

    Scoped by indentation rather than by searching the document, because
    kustomize sorts keys alphabetically and `containers:` therefore comes
    *before* `securityContext:` — so a naive first-match for `securityContext`
    finds a **container's** block, not the pod's, and a `runAsNonRoot`
    assertion would read the wrong object. The pod spec's direct children all
    share the indentation of its `containers:` key, which is the anchor used
    here.
    """
    anchor = next((l for l in lines if l.strip() == "containers:"), None)
    if anchor is None:
        return {}
    base = _indent(anchor)
    out: dict[str, str] = {}
    for i, line in enumerate(lines):
        if _indent(line) != base or not line.strip() or line.lstrip().startswith("- "):
            continue
        key, _, inline = line.strip().partition(":")
        if inline.strip():
            out[key] = inline.strip()
        else:
            out[key] = "\n".join(_block(lines[i:], key))
    return out


def _pods(manifests: str) -> dict[str, dict]:
    """`{kind/name: {"tier": ..., "tolerations": [...]}}` for pod-bearing kinds."""
    pods = {}
    for kind, name, lines in _documents(manifests):
        if kind not in ("Deployment", "StatefulSet", "DaemonSet", "Job",
                        "CronJob"):
            continue
        pods[f"{kind}/{name}"] = {
            "tier": _node_selector_tier(lines),
            "tolerations": _tolerations(lines),
        }
    return pods


def test_the_pod_scanner_works():
    """Pin the parser, including the two shapes that differ by nesting depth.

    A CronJob's pod template is four levels deeper than a Deployment's, and
    kustomize puts a sequence's `-` at the parent key's indentation rather than
    indented under it. Both of those are places a scanner quietly returns
    nothing and every assertion below passes vacuously.
    """
    sample = (
        "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: db\n"
        "spec:\n  template:\n    spec:\n      nodeSelector:\n        tier: state\n"
        "      tolerations:\n      - effect: NoSchedule\n        key: tier\n"
        "        operator: Equal\n        value: state\n"
        "      containers:\n      - name: db\n"
        "\n---\n"
        "apiVersion: batch/v1\nkind: CronJob\nmetadata:\n  name: dump\n"
        "spec:\n  jobTemplate:\n    spec:\n      template:\n        spec:\n"
        "          nodeSelector:\n            tier: pipeline\n"
        "\n---\n"
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: svc\n"
    )
    pods = _pods(sample)
    assert _pod_level(sample.split("\n---\n")[0].splitlines())["tolerations"]
    assert set(pods) == {"StatefulSet/db", "CronJob/dump"}
    assert pods["StatefulSet/db"]["tier"] == "state"
    assert pods["CronJob/dump"]["tier"] == "pipeline"
    assert pods["StatefulSet/db"]["tolerations"] == [
        {"effect": "NoSchedule", "key": "tier", "operator": "Equal",
         "value": "state"}
    ]
    assert pods["CronJob/dump"]["tolerations"] == []
    # `containers:` must not have been swallowed into the tolerations block.
    assert all("name" not in t for t in pods["StatefulSet/db"]["tolerations"])


def test_the_block_scanner_keeps_blank_lines_inside_a_block_scalar():
    """The bug this scanner shipped with for one run, pinned so it cannot return.

    `nats.conf` is a `|` block scalar with blank lines between its sections.
    An earlier `_block` ended a block at the first blank line, so `_nats_conf()`
    returned three lines and every assertion about the broker's permissions
    would have passed against a config that had been truncated away.
    """
    doc = [
        "kind: ConfigMap",
        "metadata:",
        "  name: sample",
        "data:",
        "  nats.conf: |",
        "    port: 4222",
        "",
        "    jetstream {",
        "      max_file_store: 7",
        "    }",
    ]
    body = _block(doc, "data")
    assert body[0].strip() == "nats.conf: |"
    assert "max_file_store: 7" in "\n".join(body)
    # And it still stops at a sibling key rather than running to the end.
    assert _block(doc, "metadata") == ["  name: sample"]


def test_the_container_scanner_survives_kustomizes_key_ordering():
    """The other bug this file shipped with for one run.

    kustomize emits a container's keys alphabetically, so `env:` precedes
    `name:`. Reading forward from "name: postgres-exporter" therefore skips
    the container's entire environment — which made an earlier
    `test_the_exporter_holds_no_database_password` pass against the pre-fix
    manifest that did hold the password. A test that passes before the fix is
    not coverage, so the ordering is pinned here.
    """
    doc = [
        "spec:",
        "  template:",
        "    spec:",
        "      containers:",
        "      - env:",
        "        - name: POSTGRES_PASSWORD",
        "          value: secret-for-the-db",
        "        image: timescale",
        "        name: timescaledb",
        "      - env:",
        "        - name: DATA_SOURCE_NAME",
        "          value: postgresql://fleet_exporter@127.0.0.1:5432/fleet",
        "        name: postgres-exporter",
    ]
    containers = _containers(doc)
    assert set(containers) == {"timescaledb", "postgres-exporter"}
    assert "POSTGRES_PASSWORD" in containers["timescaledb"]
    assert "POSTGRES_PASSWORD" not in containers["postgres-exporter"]
    assert "fleet_exporter@" in containers["postgres-exporter"]


def test_the_pod_level_scanner_does_not_read_a_containers_security_context():
    """The third shape that silently reads the wrong object.

    kustomize sorts keys, so `containers:` precedes `securityContext:` inside a
    pod spec. A first-match lookup for `securityContext` therefore returns the
    *container's* block — and a pod-level `runAsNonRoot` assertion made against
    it would pass or fail for reasons that have nothing to do with the pod.
    """
    doc = [
        "spec:",
        "  template:",
        "    spec:",
        "      containers:",
        "      - name: db",
        "        securityContext:",
        "          allowPrivilegeEscalation: false",
        "      securityContext:",
        "        runAsUser: 70",
        "      serviceAccountName: db",
    ]
    pod = _pod_level(doc)
    assert pod["serviceAccountName"] == "db"
    assert "runAsUser: 70" in pod["securityContext"]
    assert "allowPrivilegeEscalation" not in pod["securityContext"]


# --------------------------------------------------------------------------- #
# B-101 / B-105 / B-111 — placement
# --------------------------------------------------------------------------- #


def test_the_backup_does_not_run_on_the_node_it_is_the_backup_for():
    """B-101, CRITICAL.

    local-path binds `WaitForFirstConsumer`, so the CronJob's nodeSelector is
    what decides where the 20Gi backup PVC lands. With `tier: state` it landed
    on the same node and the same physical disk as the database — and §10 says
    "a node loss on state-1 means restore from the pg-backup CronJob", so the
    documented 24 h RPO was infinite. This is the assertion that was false.
    """
    pods = _pods(rendered())
    assert pods["CronJob/pg-backup"]["tier"] == "pipeline", (
        "the backup is pinned to the tier holding the database it backs up"
    )


def test_the_buffer_does_not_share_a_node_with_the_database_it_buffers_for():
    """B-105 (P-1).

    nats's JetStream FILE store and timescaledb's WAL, heap and indexes were
    both `tier: state` on local-path, i.e. one physical filesystem. The
    feedback is positive and undamped: DB write latency up -> the serial
    consume loop slows 1:1 -> messages go unacked -> JetStream retains more and
    does more IO on the device the DB is already queued behind. §10 accepts a
    single-node data tier because "the redundancy story is JetStream replay",
    and co-locating the two makes that story circular.
    """
    pods = _pods(rendered())
    nats, db = pods["StatefulSet/nats"], pods["StatefulSet/timescaledb"]
    assert nats["tier"] and db["tier"]
    assert nats["tier"] != db["tier"], (
        f"nats and timescaledb are both on tier={db['tier']}"
    )
    assert nats["tier"] == "pipeline"


def test_only_the_database_and_the_migrate_job_live_on_the_state_tier():
    """The drift guard, which is the half that keeps working after this wave.

    B-101 and B-105 are each one `nodeSelector` value, so either could be
    reverted — or re-introduced by a *new* workload — without the two tests
    above noticing, since they only name the resources they were filed about.
    Pinning the residency set is what makes "the data tier is one database"
    a property of the overlay rather than of whoever edited it last.
    """
    on_state = {
        name for name, pod in _pods(rendered()).items()
        if pod["tier"] == "state"
    }
    assert on_state == STATE_TIER_RESIDENTS, (
        "the state tier's residents have drifted.\n"
        f"  unexpectedly there: {sorted(on_state - STATE_TIER_RESIDENTS)}\n"
        f"  expected but gone:  {sorted(STATE_TIER_RESIDENTS - on_state)}"
    )


def test_every_state_tier_pod_tolerates_the_state_taint():
    """B-111, the half that is safe to ship first.

    A label constrains only the pods that remember to use it, which is why
    `tier=state` is being made a taint. The ordering is asymmetric: tolerations
    without the taint are inert, but the taint without tolerations leaves
    timescaledb-0 Pending forever with its volume on a node it may no longer
    use. So this asserts the tolerations exist *before* anything applies the
    taint.
    """
    key, value, effect = STATE_TAINT
    for name in sorted(STATE_TIER_RESIDENTS):
        tolerations = _pods(rendered())[name]["tolerations"]
        assert any(
            t.get("key") == key
            and t.get("value") == value
            and t.get("effect") == effect
            and t.get("operator") == "Equal"
            for t in tolerations
        ), f"{name} pins to the state tier but does not tolerate its taint"


def test_nothing_tolerates_the_state_taint_without_being_pinned_there():
    """The other direction, and the one that keeps the taint meaningful.

    A toleration is a capability, not a request: a workload that tolerates
    `tier=state` and has no nodeSelector can be scheduled onto the database's
    node by the scheduler's own accounting at any time. Copying a toleration
    into a new pod spec "to be safe" is exactly how a structural guarantee
    decays back into the convention B-111 was filed about.
    """
    key, value = STATE_TAINT[0], STATE_TAINT[1]
    offenders = [
        name for name, pod in _pods(rendered()).items()
        if pod["tier"] != "state"
        and any(t.get("key") == key and t.get("value") == value
                for t in pod["tolerations"])
    ]
    assert offenders == [], (
        f"these tolerate the state taint without pinning there: {offenders}"
    )


def test_the_state_taint_and_the_tolerations_agree():
    """The cross-file pairing, asserted as an implication so it can land late.

    B-111's other half is `node-taint: ["tier=state:NoSchedule"]` in state-1's
    RKE2 agent config, written by `rke2_config()` in deploy/fabric/fleetctl.py
    — a file this change does not own. So this asserts two things: that the
    mechanism the tolerations pair with is still there (the `node-label` the
    nodeSelectors match, which is what makes `tier=state` mean anything at
    all), and that *if* a node-taint is ever emitted it matches the toleration
    triple exactly. The second half is what stops the pairing going
    half-done in the other direction, where `tier=state:NoExecute` would evict
    a running database on the next taint reconciliation.

    Not a skip when the taint is absent: the baseline skip count is a tracked
    number and CI reads an unexpected skip as a missing dependency.
    """
    spec = importlib.util.spec_from_file_location("_fc_placement_fleetctl",
                                                  FLEETCTL)
    assert spec and spec.loader
    fleetctl = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = fleetctl
    spec.loader.exec_module(fleetctl)
    assert "fabrictestbed_extensions" not in sys.modules, (
        "importing fleetctl must not reach for fablib"
    )

    key, value, effect = STATE_TAINT
    config = fleetctl.rke2_config(value)
    assert "node-label:" in config and f"tier={value}" in config, (
        "the state node no longer carries the label every nodeSelector matches"
    )
    if "node-taint" in config:
        assert f"{key}={value}:{effect}" in config, (
            "fleetctl.py taints the state node with something other than the "
            f"taint placement.yaml tolerates ({key}={value}:{effect})"
        )


# --------------------------------------------------------------------------- #
# B-012 — a backup that can stop without saying so
# --------------------------------------------------------------------------- #


def _cronjob_doc(name: str) -> list[str]:
    for kind, doc_name, lines in _documents(rendered()):
        if kind == "CronJob" and doc_name == name:
            return lines
    raise AssertionError(f"no CronJob/{name} in the render")


def test_a_forbid_cronjob_declares_both_deadlines():
    """B-012, as a rule over every CronJob rather than one assertion.

    `concurrencyPolicy: Forbid` is correct and is also how this CronJob stops
    running without producing an error: a `pg_dump` that never exits is never
    "completed", so `Forbid` suppresses every subsequent run,
    `failedJobsHistoryLimit` never increments, and the first anyone learns of
    it is during the restore drill. The two deadlines cover different failures
    — `activeDeadlineSeconds` kills the hung run, `startingDeadlineSeconds`
    stops the controller giving up on the schedule after ~100 missed windows —
    so requiring both is the rule, not requiring either.
    """
    forbidding = []
    for kind, name, lines in _documents(rendered()):
        if kind == "CronJob" and any(
            l.strip() == "concurrencyPolicy: Forbid" for l in lines
        ):
            forbidding.append((name, lines))
    assert forbidding, "no CronJob uses Forbid -- has the backup gone?"
    for name, lines in forbidding:
        body = "\n".join(lines)
        assert re.search(r"^\s+startingDeadlineSeconds: \d+$", body, re.M), (
            f"CronJob/{name} forbids concurrency with no startingDeadlineSeconds"
        )
        assert re.search(r"^\s+activeDeadlineSeconds: \d+$", body, re.M), (
            f"CronJob/{name} forbids concurrency with no activeDeadlineSeconds "
            "on its jobTemplate, so one hung run suppresses every later one"
        )


def test_the_dump_bounds_its_own_lock_wait():
    """B-012's mechanism, not just its symptom.

    `pg_dump` takes an ACCESS SHARE lock on every table and blocks
    indefinitely behind a conflicting one. Since migration 004 that is routine
    rather than hypothetical: the compression policy runs hourly and the
    retention policy daily, and both take exclusive locks on chunks.
    `--lock-wait-timeout` turns an hour of Running-then-DeadlineExceeded into a
    loud nightly failure that `failedJobsHistoryLimit` records.
    """
    body = "\n".join(_cronjob_doc("pg-backup"))
    assert "--lock-wait-timeout=" in body, (
        "pg_dump can block behind 004's compression policy with no bound"
    )


def test_the_dump_does_not_rely_on_a_statement_timeout_pg_dump_resets():
    """B-012 prescribed a fix that does not work; this stops it being re-added.

    The finding asked for `-c statement_timeout=1800000` on the dump's
    connection. Verified against this exact image —
    `strings $(command -v pg_dump)` in timescale/timescaledb:2.17.2-pg16 —
    pg_dump's own session setup issues `SET statement_timeout = 0`,
    `SET lock_timeout = 0` and `SET idle_in_transaction_session_timeout = 0`
    *after* any PGOPTIONS are applied, so an inherited statement_timeout cannot
    survive. A bound that looks present and is not is worse than an absent one,
    because `activeDeadlineSeconds` then looks like belt-and-braces.
    """
    body = "\n".join(_cronjob_doc("pg-backup"))
    dump = "\n".join(
        l for l in body.splitlines()
        if "pg_dump" in l or "PGOPTIONS" in l or "statement_timeout" in l
    )
    assert "PGOPTIONS" not in dump
    assert "statement_timeout" not in dump, (
        "pg_dump resets statement_timeout to 0 in setup_connection(); use "
        "--lock-wait-timeout and activeDeadlineSeconds instead"
    )


# --------------------------------------------------------------------------- #
# B-209 / B-102 — the broker's own configuration
# --------------------------------------------------------------------------- #


def _nats_conf() -> str:
    """The `nats.conf` the nats-config ConfigMap ships, as rendered.

    Taken from the render rather than from nats.yaml so this covers the body
    after kustomize's YAML round-trip, which is where a block scalar loses an
    indent level. The same text was fed to `nats-server -c ... -t` and to a
    publish-permission probe during this change; those need a container, so
    what executes here is the structure.
    """
    for kind, name, lines in _documents(rendered()):
        if kind == "ConfigMap" and name == "nats-config":
            body = _block(lines, "data")
            start = next(
                (i for i, l in enumerate(body) if l.strip() == "nats.conf: |"),
                None,
            )
            assert start is not None, "nats-config has no nats.conf key"
            return "\n".join(l[4:] for l in body[start + 1:])
    raise AssertionError("no ConfigMap/nats-config in the render")


def test_nats_runs_from_the_config_map_it_declares():
    """The wiring, because an unmounted ConfigMap is a convincing no-op.

    Every assertion below this one is about the *contents* of a file. If the
    StatefulSet still carried `-js -sd /data -m 8222` they would all pass
    against a server running with no authorization at all, which is precisely
    B-209.
    """
    for kind, name, lines in _documents(rendered()):
        if (kind, name) == ("StatefulSet", "nats"):
            body = "\n".join(lines)
            assert "/etc/nats/nats.conf" in body, "nats does not load a config"
            assert "- -c" in body, "nats is not started with -c"
            assert "name: nats-config" in body, "the ConfigMap is not mounted"
            assert "-js" not in body, (
                "argv still enables JetStream; the config file should"
            )
            return
    raise AssertionError("no StatefulSet/nats in the render")


@pytest.mark.parametrize("subject", [
    "$JS.API.STREAM.DELETE.>",
    "$JS.API.STREAM.MSG.DELETE.>",
    "$JS.API.CONSUMER.DELETE.>",
    "$SYS.>",
])
def test_the_broker_denies_the_subjects_that_destroy_the_buffer(subject):
    """B-209.

    nats-server had no authorization block at all, so anything with a route to
    4222 could `$JS.API.STREAM.DELETE.TELEMETRY` and delete the buffer whose
    replay is this architecture's entire redundancy claim. The only control was
    a NetworkPolicy, and networkpolicy.yaml's own header says what is wrong
    with that being the only one: "kind's default CNI may not enforce
    NetworkPolicy at all, in which case everything here silently passes".
    """
    conf = _nats_conf()
    assert "no_auth_user:" in conf, "no user to attach permissions to"
    assert f'"{subject}"' in conf, f"{subject} is publishable by anything"


def test_the_broker_still_allows_purging_the_dlq():
    """The deny-list must not quietly revoke a capability A-101 depends on.

    TELEMETRY carries `deny_purge=True` at the stream level, which is stronger
    than a user permission and is a documented one-way door. The DLQ
    deliberately does not: `_dlq_stream_config()` says "a DLQ is meant to be
    drained by hand once the payloads have been looked at, so purge stays
    available". A blanket `$JS.API.STREAM.PURGE.>` deny here would take that
    away, and nothing else in the repository would have noticed.
    """
    assert "$JS.API.STREAM.PURGE" not in _nats_conf(), (
        "denying purge revokes the DLQ drain the dead-letter design relies on"
    )


def _literal_int(source: str, name: str) -> int:
    """`name: int = <constant arithmetic>` from a settings module, via ast.

    The service's settings module imports pydantic-settings, which CI does not
    install for this suite, so the value is read out of the source rather than
    by importing it. `ast.literal_eval` cannot do `4 * 1024**3`, hence the
    three-node evaluator.
    """
    def value(node):
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.BinOp):
            left, right = value(node.left), value(node.right)
            if isinstance(node.op, ast.Mult):
                return left * right
            if isinstance(node.op, ast.Pow):
                return left ** right
            if isinstance(node.op, ast.Add):
                return left + right
        raise AssertionError(f"unsupported expression for {name}")

    for node in ast.walk(ast.parse(source)):
        if (isinstance(node, ast.AnnAssign)
                and isinstance(node.target, ast.Name)
                and node.target.id == name
                and node.value is not None):
            return value(node.value)
    raise AssertionError(f"{name} not found")


def test_the_jetstream_store_cap_matches_the_streams_and_the_volume():
    """B-102, in the one place it is fixable in config rather than by alerting.

    local-path is a hostPath bind-mount with no capacity enforcement, so the
    5Gi claim is advisory and an overrun lands on the node's filesystem rather
    than on the volume — which is why §6.4's clean-failure model cannot occur.
    JetStream does its own accounting, so `max_file_store` is a real bound, and
    this is the arithmetic that has to hold for it to be the *right* bound:

        TELEMETRY max_bytes + TELEMETRY_DLQ max_bytes
            <= max_file_store < the volume

    The left inequality means the cap cannot cut in before the streams' own
    limits (which `discard: new` already turns into ingest's 503). The right
    one means the cap, not the unenforced claim, is what the server hits first.
    Both sides moved under this file once already: the DLQ landed on this file
    store after the 5Gi was chosen against 4 GiB alone.
    """
    conf = _nats_conf()
    match = re.search(r"max_file_store:\s*(\d+)", conf)
    assert match, "JetStream has no store cap, so the PVC size is advisory only"
    cap = int(match.group(1))

    settings = INGEST_SETTINGS.read_text(encoding="utf-8")
    streams = (_literal_int(settings, "stream_max_bytes")
               + _literal_int(settings, "dlq_max_bytes"))

    volume = None
    for kind, name, lines in _documents(rendered()):
        if (kind, name) == ("StatefulSet", "nats"):
            size = re.search(r"storage:\s*(\d+)Gi", "\n".join(lines))
            assert size, "the nats volume claim has no Gi size"
            volume = int(size.group(1)) * 1024 ** 3
    assert volume, "no StatefulSet/nats in the render"

    assert streams <= cap, (
        f"declared streams total {streams} B but the store cap is {cap} B, so "
        "JetStream refuses writes before either stream reaches its own limit"
    )
    assert cap < volume, (
        f"the store cap {cap} B is not inside the {volume} B claim, so the "
        "real wall is the node filesystem rather than the broker"
    )


# --------------------------------------------------------------------------- #
# A-127 / B-211 — the exporter's credentials
# --------------------------------------------------------------------------- #


def _exporter() -> str:
    for kind, name, lines in _documents(rendered()):
        if (kind, name) == ("StatefulSet", "timescaledb"):
            containers = _containers(lines)
            assert "postgres-exporter" in containers, (
                f"no postgres-exporter sidecar; found {sorted(containers)}"
            )
            return containers["postgres-exporter"]
    raise AssertionError("no StatefulSet/timescaledb in the render")


def test_the_exporter_connects_as_the_least_privilege_role():
    """A-127.

    The metrics sidecar authenticated as POSTGRES_USER, which is the bootstrap
    superuser *and* the owner of every table — so a scraper held DROP and
    TRUNCATE on the whole schema. 004's `fleet_exporter` has pg_monitor and no
    privilege on any table, which is what postgres_exporter's collectors
    actually need.
    """
    dsn = next(
        (l for l in _exporter().splitlines()
         if "postgresql://" in l and "127.0.0.1" in l),
        None,
    )
    assert dsn, "the exporter has no loopback DSN"
    assert "fleet_exporter@" in dsn, (
        "the exporter still authenticates as the table owner"
    )


def test_the_exporter_holds_no_database_password():
    """B-211's residual, which the role change is what makes closable.

    `$(VAR)` composition keeps the password out of `kubectl get -o yaml`, but
    the expanded string is still in the container's environment, so
    /proc/<pid>/environ, `kubectl exec env` and any crash dump carry it. A
    NULL-password LOGIN role over loopback needs no password at all — the
    image's pg_hba.conf has `host all all 127.0.0.1/32 trust` — so the right
    answer is for the sidecar not to have one.
    """
    assert "POSTGRES_PASSWORD" not in _exporter(), (
        "the exporter container still receives the database password"
    )


def test_every_role_a_manifest_dsn_names_is_created_by_a_migration():
    """A-127 step 5, from the manifest side.

    A DSN naming a role is a promise that something creates it. Both of the
    roles now named in these manifests come from 004, and nothing else in the
    repository would catch a 005 that renames one, or a DSN typo —
    `permission denied`/`role does not exist` arrives at runtime, in a pod.

    **Limit, stated because it is the interesting half.** This checks that the
    SQL creating the role exists in `db/migrations/`. It does *not* check that
    the migrate Job ships it, and today it does not: `migrate.sh` globs
    `/migrations/*.sql` from the `migrations` ConfigMap, which
    `deploy/k8s/base/kustomization.yaml` generates from an explicit file list
    that stops at 003. The assertion for that is the strict xfail below.
    """
    dsn_roles = set()
    for kind, name, lines in _documents(rendered()):
        for line in lines:
            for role in re.findall(r"postgresql://([A-Za-z_][A-Za-z0-9_]*)[@:]",
                                   line):
                dsn_roles.add(role)
    assert dsn_roles, "no literal DSN roles found -- has the scanner drifted?"

    sql = {p.name: p.read_text(encoding="utf-8") for p in
           sorted(MIGRATIONS.glob("*.sql"))}
    for role in sorted(dsn_roles):
        creators = [n for n, text in sql.items()
                    if role in text and "CREATE ROLE" in text]
        assert creators, f"no migration creates the role {role!r}"


def test_every_migration_reaches_the_cluster():
    """The gap the test above deliberately does not cover.

    `migrate.sh` applies `/migrations/*.sql`, and that directory is a ConfigMap
    built from a hand-maintained list of filenames. Adding a migration to
    `db/migrations/` therefore does nothing on Kubernetes until the list is
    edited too, and the failure is silent in the worst way: `migrate: up to
    date`, exit 0, and a database missing whatever the new file did.

    That is not hypothetical — it is how this test was born. Migration 004
    shipped in Wave 1 and was never added to the generator, so compression,
    7-day retention, both continuous aggregates, the `rollup_state` table the
    processor's TRIPS statement reads and all three least-privilege roles were
    absent on every Kubernetes deployment, while three DSNs already named those
    roles. The assertion was committed as a `strict` xfail against that state
    and turned red the moment the line landed, which is the whole reason to
    prefer a strict xfail over a skip: a skip would still be sitting here.
    """
    listed = BASE_KUSTOMIZATION.read_text(encoding="utf-8")
    missing = [p.name for p in sorted(MIGRATIONS.glob("*.sql"))
               if p.name not in listed]
    assert missing == [], (
        f"migrations present in db/migrations but never mounted: {missing}"
    )


# --------------------------------------------------------------------------- #
# The storage-class patch census — no finding ID
# --------------------------------------------------------------------------- #
#
# THE FAILURE MODE. A claim in `deploy/k8s/base/` that names no
# `storageClassName` needs a JSON6902 patch in
# `deploy/k8s/overlays/fabric/kustomization.yaml` to acquire one. Without it,
# on FABRIC the pod stays Pending forever and the scheduler reports
#
#     0/5 nodes are available: pod has unbound immediate PersistentVolumeClaims
#
# and nothing else: no event on the Deployment, no failing probe, no container
# log, because the container never starts.
#
# WHY NOTHING LOCAL REPRODUCES IT. On `kind` the identical base manifest binds,
# because kind ships a default StorageClass that silently satisfies any claim
# that asks for nothing. So `./fc.sh k8s-up && ./fc.sh k8s-verify` is green and
# gives no hint. RKE2 ships NO provisioner of its own — local-path is a k3s
# component installed separately by the bring-up, see the `LOCAL_PATH_VERSION`
# note near the top of `fc.sh` — so FABRIC is the only environment where the
# omission shows, and it shows at deploy time on a remote slice.
#
# THE CLAIM THAT WAS ACTUALLY MISSING: `prometheus-data`, declared in
# `deploy/k8s/base/monitoring.yaml`. It arrived with the monitoring work after
# this overlay's patch list was written, so it never got the patch the other
# three claims have. kustomize warns about nothing here — an unpatched claim is
# not an error, the overlay builds clean, and `kubectl kustomize` exits 0. That
# is what makes a test the only place this can be caught.
#
# DELIBERATELY NOT DONE, so it is not re-litigated:
#
#  - No equivalent check for the `kind` overlay. Two reasons. It cannot render
#    here: the kind overlay needs its gitignored `secret.env`, which CI only
#    supplies in the `manifests` job, so a kind render in the `test` job fails
#    (the module docstring above states this for the file as a whole). And it
#    does not need the check: kind's default StorageClass binds an unpatched
#    claim, which is precisely why this is a FABRIC-only invariant.
#  - No assertion on a claim's declared SIZE, and no capacity assertion of any
#    kind. local-path is a hostPath bind mount that enforces no capacity at all
#    — that is B-102 — so a declared size is advisory. Asserting on it would
#    imply a guarantee the StorageClass does not make. The one real bound is
#    JetStream's own accounting, already asserted by
#    `test_the_jetstream_store_cap_matches_the_streams_and_the_volume`.


def _claim_entries(lines: list[str], key: str) -> list[list[str]]:
    """Split a block SEQUENCE into one line list per entry, indent-normalised.

    Same idea as `_containers()` above, with one extra step. kustomize puts a
    sequence's `-` at the parent key's own indentation, so an entry's first
    line reads `  - metadata:` while its siblings read `    spec:`. That makes
    `_block(entry, "metadata")` miss — `"- metadata:".strip()` is not
    `"metadata:"` — while `_block(entry, "spec")` hits, and a scanner that can
    read `spec` but not `metadata` silently loses every claim's name. So the
    leading `- ` is rewritten to two spaces, after which every key in the entry
    sits at one consistent depth and both lookups work.

    This matters for `volumeClaimTemplates:`, where `metadata.name` is the only
    thing distinguishing one template from another, and a StatefulSet may
    legitimately declare more than one.
    """
    body = _block(lines, key)
    if not body:
        return []
    base = _indent(body[0])
    entries: list[list[str]] = []
    for line in body:
        text = line.lstrip()
        if _indent(line) == base and text.startswith("- "):
            # Rewrite "  - metadata:" to "    metadata:" so the entry's keys
            # are all at base + 2 and `_block` can find any of them.
            entries.append([" " * (base + 2) + text[2:]])
            continue
        if entries:
            entries[-1].append(line)
    return entries


def _direct_child(block: list[str], key: str) -> str | None:
    """A block's DIRECT child scalar `key: value`, or None.

    Direct, not nested, and that is the whole point. A claim spec contains
    `resources: {requests: {storage: 5Gi}}`, so a first-match scan for any key
    inside the spec can return something four levels down. The direct-child
    depth is taken from the block's own first non-blank line.
    """
    depth = next((_indent(l) for l in block if l.strip()), None)
    if depth is None:
        return None
    for line in block:
        if _indent(line) != depth or not line.strip():
            continue
        name, sep, value = line.strip().partition(":")
        if sep and name == key:
            return value.strip()
    return None


def _storage_claims(manifests: str) -> dict[str, str | None]:
    """`{claim identifier: its storageClassName or None}` for every claim.

    Covers the two shapes a storage claim takes in these manifests, because
    only covering one is how `prometheus-data` went unnoticed:

      1. a standalone `kind: PersistentVolumeClaim` document — today
         `pg-backup` (deploy/k8s/base/pg-backup.yaml) and `prometheus-data`
         (deploy/k8s/base/monitoring.yaml). `storageClassName` is a direct
         child of the document's own `spec:`.
      2. every entry of a StatefulSet's `volumeClaimTemplates:` — today
         `nats` and `timescaledb`, both with one template named `data`. Entries
         are ITERATED rather than index-0-only: a StatefulSet may declare
         several templates, and a second one would otherwise be invisible here
         even though it needs its own patch. The kustomization's JSON6902
         patches do hardcode `/0/`, which is correct for today's single
         templates and is a thing to revisit if a second one is ever added —
         this scanner is deliberately the more general of the two.

    A missing key yields None rather than being skipped, so "no storage class"
    is a reported verdict and not an absent entry.
    """
    claims: dict[str, str | None] = {}
    for kind, name, lines in _documents(manifests):
        if kind == "PersistentVolumeClaim":
            claims[f"PersistentVolumeClaim/{name}"] = _direct_child(
                _block(lines, "spec"), "storageClassName"
            )
        elif kind == "StatefulSet":
            for entry in _claim_entries(lines, "volumeClaimTemplates"):
                template = _direct_child(_block(entry, "metadata"), "name")
                claims[f"StatefulSet/{name}:{template}"] = _direct_child(
                    _block(entry, "spec"), "storageClassName"
                )
    return claims


def test_the_storage_claim_scanner_works():
    """Pin the parser before anything is asserted with it.

    A drift test is only as good as its parser (module docstring), and this one
    has three ways to return nothing and pass every assertion below vacuously:
    the sequence `-` sitting at the parent key's indentation, `metadata` and
    `spec` being siblings at the same depth inside one entry, and
    `storageClassName` being a direct child of `spec` while `storage:` lives
    three levels further down inside `resources.requests`.

    The sample covers all of them plus the case that matters most: a
    StatefulSet with TWO templates where only the first has a storage class. A
    scanner that reads index 0 only, as the kustomization's JSON6902 patches
    do, reports this sample as entirely fine.
    """
    sample = (
        "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: db\n"
        "spec:\n  volumeClaimTemplates:\n  - metadata:\n      name: data\n"
        "    spec:\n      accessModes:\n      - ReadWriteOnce\n"
        "      resources:\n        requests:\n          storage: 20Gi\n"
        "      storageClassName: local-path\n"
        "  - metadata:\n      name: wal\n"
        "    spec:\n      accessModes:\n      - ReadWriteOnce\n"
        "      resources:\n        requests:\n          storage: 5Gi\n"
        "\n---\n"
        "apiVersion: v1\nkind: PersistentVolumeClaim\nmetadata:\n  name: dump\n"
        "spec:\n  accessModes:\n  - ReadWriteOnce\n  resources:\n"
        "    requests:\n      storage: 8Gi\n"
        "\n---\n"
        "apiVersion: v1\nkind: Service\nmetadata:\n  name: svc\n"
        "spec:\n  ports:\n  - port: 9090\n"
    )
    claims = _storage_claims(sample)
    # The Service must not appear: a scanner that keyed off `spec:` alone would
    # invent a claim for every resource in the render.
    assert set(claims) == {
        "StatefulSet/db:data", "StatefulSet/db:wal",
        "PersistentVolumeClaim/dump",
    }
    assert claims["StatefulSet/db:data"] == "local-path"
    # The second template and the bare claim are the two "missing" verdicts.
    assert claims["StatefulSet/db:wal"] is None
    assert claims["PersistentVolumeClaim/dump"] is None
    # And `resources.requests.storage` was not mistaken for a direct child.
    assert "20Gi" not in str(claims.values())


def test_every_storage_claim_names_a_storage_class():
    """The invariant, in two halves: the general rule, then this overlay's.

    GENERAL HALF (the first assertion). Every storage claim the fabric overlay
    renders must name a StorageClass explicitly. This is the assertion that was
    FALSE for `PersistentVolumeClaim/prometheus-data` before the patch was
    added to `deploy/k8s/overlays/fabric/kustomization.yaml`, and it is the
    half that generalises: it will fail for the next claim anyone adds under
    `deploy/k8s/base/` without patching the overlay, whatever that claim is
    for. The symptom it replaces is a Pending pod on a remote five-node slice
    reporting `0/5 nodes are available: pod has unbound immediate
    PersistentVolumeClaims`, which reproduces nowhere locally because kind's
    default StorageClass binds an unpatched claim.

    OVERLAY-SPECIFIC HALF (the second assertion). The value must be exactly
    `local-path`. This is not a general Kubernetes rule — it is true of FABRIC
    because RKE2 ships no storage provisioner of its own, so local-path, which
    the bring-up installs separately (`LOCAL_PATH_VERSION` near the top of
    `fc.sh`), is the only class that exists on the cluster. Naming any other
    value renders fine and fails identically to naming none. If FABRIC ever
    gains a second provisioner, this is the assertion to relax; the one above
    it stays.
    """
    claims = _storage_claims(rendered())

    unbound = sorted(name for name, cls in claims.items() if not cls)
    assert unbound == [], (
        "these claims name no StorageClass, so on FABRIC their pods stay "
        "Pending with 'pod has unbound immediate PersistentVolumeClaims' and "
        "no other symptom. Add an `op: add` patch for each to "
        "deploy/k8s/overlays/fabric/kustomization.yaml: " + str(unbound)
    )

    wrong = sorted(
        f"{name}={cls}" for name, cls in claims.items() if cls != "local-path"
    )
    assert wrong == [], (
        "RKE2 ships no storage provisioner, so local-path is the only class "
        "that exists on a FABRIC slice; these name something else and will "
        "not bind: " + str(wrong)
    )


def test_the_storage_claim_census_is_complete():
    """The anti-vacuity guard, as a set rather than a count.

    Both assertions above iterate `_storage_claims()`. A scanner that returns
    an empty dict — because kustomize changed its emitted indentation, or
    because a key moved — passes both of them with an empty loop and reports
    nothing wrong. So the claims found are pinned against
    `FABRIC_STORAGE_CLAIMS`, which fails loudly in both directions: a claim
    that silently vanished from the render, and a claim that was added to
    `deploy/k8s/base/` without this file being considered.

    Read a failure here as a prompt, not as a bug in the test. A new claim is
    *supposed* to trip it. The fix is the patch in
    `deploy/k8s/overlays/fabric/kustomization.yaml` first, then the new
    identifier in `FABRIC_STORAGE_CLAIMS`. See that constant's own comment for
    why doing only the second half is the dangerous order.
    """
    found = set(_storage_claims(rendered()))
    assert found == FABRIC_STORAGE_CLAIMS, (
        "the rendered storage claims have drifted from the census.\n"
        f"  new, needing a patch in the overlay: "
        f"{sorted(found - FABRIC_STORAGE_CLAIMS)}\n"
        f"  expected but gone from the render:   "
        f"{sorted(FABRIC_STORAGE_CLAIMS - found)}"
    )
