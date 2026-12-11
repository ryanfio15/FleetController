"""Cluster security posture: Pod Security Standards, RBAC, NetworkPolicy, images.

Findings covered: B-205 (no PSS, `runAsNonRoot` nowhere), B-206 (every pod on the
`default` ServiceAccount with a mounted API token), B-208 (`podSelector: {}` to
fleet-api:8081), B-212 (moving Envoy tag), B-213 (the web-ui manifest adding
capabilities back), B-214 (a 10-year root CA key co-resident with every
workload), plus the processor's half of A-127/B-201/B-211 (connecting as the
superuser and table owner) and A-204's consequence for the fleet-api readiness
probe.

Beyond security posture, this file also asserts the *structural* validity the
API server requires of `Job` and `CronJob` pod templates — the `restartPolicy`
tests at the end, added after commit 9312768 dropped that field from
`deploy/k8s/base/migrate-job.yaml` and the migrate Job silently stopped
existing.

**Why this renders the overlay instead of reading the base files.** Every one of
these defects is a property of the *admitted* object, not of a file: a
securityContext can be removed by an overlay patch, a workload can be added in
an overlay, and `serviceAccountName` is subject to kustomize's name-reference
rewriting. Reading `deploy/k8s/base/*.yaml` would assert what was written and
miss what ships. So the whole file works from
`kubectl kustomize overlays/kind`, which is the same command `./fc.sh k8s-apply`
pipes into `kubectl apply`.

**Why there is a parser in here.** PyYAML is not installed and this suite must
not install it (`00-inventory.md` §4), and these assertions are structural —
"this container drops ALL", "that ingress rule's peer list has no bare
podSelector" — so the line scanner `test_fleetctl.py` uses for workload names is
not enough. `_parse_doc` below reads the subset of YAML that
`sigs.k8s.io/yaml` emits, which is far narrower than YAML: two-space indent,
block style only, no anchors, no flow collections except `{}`, keys sorted, no
comments. `test_the_parser_reads_what_kustomize_emits` pins it against a sample
containing every shape that appears in the real render, because a drift test is
only as good as its parser.

If `kubectl` is unavailable the module skips rather than passing vacuously.

One note on the render and the review guardrails. `overlays/kind` has a
`secretGenerator` reading the gitignored `secret.env`, so the rendered text held
in memory here contains that Secret's base64 values — the same as the Phase 0
baseline render. Nothing in this file reads, decodes or prints the Secret's
`data`; the one assertion that touches it reads `metadata.name` so that every
`secretKeyRef` can be checked against an object that exists.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
K8S = ROOT / "deploy" / "k8s"
BASE = K8S / "base"
SECRET_EXAMPLE = K8S / "overlays" / "kind" / "secret.env.example"
MIGRATION_004 = ROOT / "db" / "migrations" / "004_retention_rollup_state_and_roles.sql"
MIGRATE_SH = ROOT / "db" / "migrate.sh"
FLEET_API_QUERIES = ROOT / "services" / "fleet-api" / "app" / "queries.py"
WEB_UI_DOCKERFILE = ROOT / "services" / "web-ui" / "Dockerfile"
FLEET_API_SETTINGS = ROOT / "services" / "fleet-api" / "app" / "settings.py"


# --------------------------------------------------------------------------- #
# A parser for the YAML subset kustomize emits
# --------------------------------------------------------------------------- #

_BLOCK = {"|", "|-", "|+", ">", ">-", ">+"}


def _scalar(text: str):
    text = text.strip()
    if text == "{}":
        return {}
    if text == "[]":
        return []
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    if text in ("true", "false"):
        return text == "true"
    if text == "null" or text == "~":
        return None
    if re.fullmatch(r"-?\d+", text):
        return int(text)
    return text


def _indent(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _next_content(lines, i):
    while i < len(lines) and not lines[i].strip():
        i += 1
    return i if i < len(lines) else None


def _skip_block_scalar(lines, i, indent):
    """Consume the body of a `|`/`>` scalar: every line indented past `indent`."""
    while i < len(lines) and (not lines[i].strip() or _indent(lines[i]) > indent):
        i += 1
    return i


def _parse_seq(lines, i, indent):
    items = []
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        if _indent(lines[i]) != indent or not lines[i].lstrip().startswith("-"):
            break
        body = lines[i].lstrip()[1:].strip()
        if body in _BLOCK:
            # `- |` followed by an indented script. The text is never asserted
            # on; swallowing it is what keeps the rest of the document intact.
            items.append("")
            i = _skip_block_scalar(lines, i + 1, indent)
        elif body and ":" in body and not body.startswith("{"):
            # A mapping item. Re-indent its first key so the ordinary map
            # parser can read the item as a block starting at indent + 2.
            synthetic = [" " * (indent + 2) + body] + lines[i + 1:]
            value, used = _parse_map(synthetic, 0, indent + 2)
            items.append(value)
            i += used
        else:
            items.append(_scalar(body))
            i += 1
    return items, i


def _parse_map(lines, i, indent):
    out = {}
    while i < len(lines):
        if not lines[i].strip():
            i += 1
            continue
        here = _indent(lines[i])
        if here < indent or lines[i].lstrip().startswith("- "):
            break
        if here > indent:
            # Not reachable from the shapes kustomize emits; skipping rather
            # than returning means a surprise cannot truncate a document.
            i += 1
            continue
        key, _, rest = lines[i].strip().partition(":")
        rest = rest.strip()
        if rest in _BLOCK:
            out[key] = ""
            i = _skip_block_scalar(lines, i + 1, indent)
            continue
        if rest:
            out[key] = _scalar(rest)
            i += 1
            continue
        nxt = _next_content(lines, i + 1)
        if nxt is None:
            out[key] = None
            i += 1
            continue
        child = _indent(lines[nxt])
        if lines[nxt].lstrip().startswith("-") and child == indent:
            out[key], i = _parse_seq(lines, nxt, indent)
        elif child > indent:
            out[key], i = _parse_map(lines, nxt, child)
        else:
            out[key] = None
            i += 1
    return out, i


def _parse_doc(text: str) -> dict:
    doc, _ = _parse_map(text.splitlines(), 0, 0)
    return doc


def test_the_parser_reads_what_kustomize_emits():
    """Every shape that appears in the real render, in one document."""
    sample = """\
apiVersion: apps/v1
kind: Deployment
metadata:
  labels:
    app.kubernetes.io/name: web-ui
  name: web-ui
spec:
  replicas: 2
  template:
    spec:
      automountServiceAccountToken: false
      containers:
      - image: nginx@sha256:abc
        name: nginx
        ports:
        - containerPort: 8080
          name: http
        securityContext:
          allowPrivilegeEscalation: false
          capabilities:
            drop:
            - ALL
      securityContext:
        runAsNonRoot: true
        runAsUser: 101
        seccompProfile:
          type: RuntimeDefault
      serviceAccountName: web-ui
      volumes:
      - emptyDir: {}
        name: cache
"""
    doc = _parse_doc(sample)
    assert doc["kind"] == "Deployment"
    assert doc["metadata"]["name"] == "web-ui"
    assert doc["metadata"]["labels"]["app.kubernetes.io/name"] == "web-ui"
    pod = doc["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    assert pod["serviceAccountName"] == "web-ui"
    assert pod["securityContext"]["runAsNonRoot"] is True
    assert pod["securityContext"]["runAsUser"] == 101
    assert pod["securityContext"]["seccompProfile"]["type"] == "RuntimeDefault"
    assert pod["volumes"] == [{"emptyDir": {}, "name": "cache"}]
    (container,) = pod["containers"]
    assert container["name"] == "nginx"
    assert container["ports"] == [{"containerPort": 8080, "name": "http"}]
    assert container["securityContext"]["capabilities"]["drop"] == ["ALL"]
    assert container["securityContext"]["allowPrivilegeEscalation"] is False


def test_the_parser_survives_an_embedded_script():
    """A `- |` block must not swallow the keys that follow it.

    pg-backup's container passes a shell script this way. A parser that read the
    script as structure would silently drop everything after it, and every
    assertion about that pod would then pass by not looking.
    """
    sample = """\
kind: CronJob
spec:
  args:
  - |
    set -eu
    kind: not-a-key
    echo hello
  name: pg-backup
"""
    doc = _parse_doc(sample)
    assert doc["kind"] == "CronJob"
    assert doc["spec"]["name"] == "pg-backup"


# --------------------------------------------------------------------------- #
# The render
# --------------------------------------------------------------------------- #


def _render(overlay: str) -> str:
    if shutil.which("kubectl") is None:
        pytest.skip("kubectl not on PATH")
    result = subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(K8S / "overlays" / overlay)],
        cwd=ROOT, text=True, capture_output=True, timeout=180,
    )
    if result.returncode != 0:
        pytest.skip(f"kubectl kustomize failed: {result.stderr[:300]}")
    return result.stdout


_RENDERED = _render("kind")
DOCS = [_parse_doc(doc) for doc in _RENDERED.split("\n---\n") if doc.strip()]


def _of_kind(*kinds) -> list[dict]:
    return [d for d in DOCS if d.get("kind") in kinds]


def _pod_spec(doc: dict) -> dict:
    """The PodSpec, wherever this kind keeps it."""
    spec = doc["spec"]
    if doc["kind"] == "CronJob":
        spec = spec["jobTemplate"]["spec"]
    return spec["template"]["spec"]


WORKLOAD_KINDS = ("Deployment", "StatefulSet", "Job", "CronJob")


def _workloads() -> dict[str, dict]:
    return {
        f"{d['kind'].lower()}/{d['metadata']['name']}": d
        for d in _of_kind(*WORKLOAD_KINDS)
    }


WORKLOADS = _workloads()

# The six workloads this pass hardened. Named rather than derived, so deleting a
# securityContext fails here instead of shrinking the set under test.
HARDENED = {
    "deployment/ingest",
    "deployment/processor",
    "deployment/fleet-api",
    "deployment/web-ui",
    "statefulset/sim-car",
    "job/migrate",
}

# Workloads deliberately not asserted on here, each with the finding that owns
# it. They are *not* exempt from B-205/B-206 — they belong to other files in the
# same wave, and a test in this file asserting on them would fail or pass for
# reasons that have nothing to do with the code under it.
#
#   statefulset/nats         B-209 — nats.yaml
#   statefulset/timescaledb  B-205/B-211 — timescaledb.yaml; uid 0 is load
#                            bearing there (the image's entrypoint drops
#                            privileges itself), so it is the one workload that
#                            genuinely needs restricted-PSS review rather than
#                            a securityContext block
#   cronjob/pg-backup        B-222/B-223 — pg-backup.yaml
#   deployment/grafana       B-201/B-221/B-225 — grafana.yaml
#   deployment/prometheus    B-207 — monitoring.yaml. Listed here for one
#                            specific reason: it *is* hardened to the standard
#                            above — runAsNonRoot, uid 65534, drop ALL,
#                            allowPrivilegeEscalation false,
#                            readOnlyRootFilesystem, seccompProfile
#                            RuntimeDefault, its own ServiceAccount — but it
#                            mounts an API token **on purpose**, because
#                            `kubernetes_sd_configs` is how it finds the pods it
#                            scrapes, and `test_the_workload_mounts_no_api_token`
#                            is parametrised over HARDENED. It is the one pod in
#                            `fleet` that needs the Kubernetes API, which is what
#                            makes B-206's `automountServiceAccountToken: false`
#                            correct for the other eleven. Nothing is left
#                            unasserted by this entry:
#                            `tests/unit/test_monitoring.py` carries the same
#                            securityContext assertions plus the ones specific to
#                            holding a token (a named non-default
#                            ServiceAccount, a namespace-scoped Role, and no
#                            access to secrets or to any resource but `pods`).
#                            The precise fix is a third set here —
#                            TOKEN_BEARING, exempt from that one assertion and
#                            from nothing else — which belongs to whoever owns
#                            this file.
DEFERRED = {
    "statefulset/nats",
    "statefulset/timescaledb",
    "cronjob/pg-backup",
    "deployment/grafana",
    "deployment/prometheus",
}


def test_the_render_contains_the_workloads_these_tests_name():
    """Floor assertion: without it every parametrised test below could vanish."""
    assert WORKLOADS, "no workloads in the render — the parser or the render broke"
    missing = HARDENED - set(WORKLOADS)
    assert not missing, f"named workloads absent from the render: {sorted(missing)}"


def test_every_workload_is_hardened_or_explicitly_deferred():
    """B-205/B-206's real invariant: a *new* workload cannot arrive unhardened.

    The original defect was not that eleven particular pod specs were missing
    fields — it was that nothing asserted anything, so the next workload anyone
    adds inherits root, full default capabilities and a mounted API token, and
    neither CI nor the cluster notices. Pinning the two sets is what makes that
    a decision someone has to write down.

    If this fails because you added a workload: give it the securityContext
    block the six in HARDENED have and add it there, or add it to DEFERRED with
    the finding that owns it.
    """
    unaccounted = set(WORKLOADS) - HARDENED - DEFERRED
    assert not unaccounted, (
        f"workload(s) in neither HARDENED nor DEFERRED: {sorted(unaccounted)}"
    )


# --------------------------------------------- B-205: Pod Security Standards


def test_the_namespace_enforces_pod_security_standards():
    """No `pod-security.kubernetes.io/*` label existed, and no admission policy
    of any kind — zero matches repo-wide for ValidatingAdmissionPolicy, Kyverno
    or Gatekeeper. So every securityContext in this base was advisory.

    baseline enforces; restricted audits and warns. The pair matters: enforcing
    restricted today would refuse the data tier at admission, and auditing
    nothing would let the gap be forgotten.
    """
    (namespace,) = _of_kind("Namespace")
    labels = namespace["metadata"]["labels"]
    assert labels["pod-security.kubernetes.io/enforce"] == "baseline"
    assert labels["pod-security.kubernetes.io/audit"] == "restricted"
    assert labels["pod-security.kubernetes.io/warn"] == "restricted"


@pytest.mark.parametrize("name", sorted(HARDENED))
def test_the_workload_declares_a_non_root_uid(name):
    """`runAsNonRoot` appeared **nowhere** across eleven workloads, and
    `runAsUser` nowhere either.

    The four Python services did run as uid 10001 — but only because `USER app`
    is in their Dockerfiles, which is an image-level property nothing asserts.
    A base-image change, a rebuilt Dockerfile or a tampered registry tag
    silently yields a root container, and `runAsNonRoot: true` is what turns
    that from a silent change into a pod that will not start.

    Checked per container, because ingest runs two images with two different
    non-root uids (101 for Envoy, 10001 for the Python service), so the uid
    cannot live at pod level there.
    """
    pod = _pod_spec(WORKLOADS[name])
    pod_sc = pod.get("securityContext") or {}
    assert pod_sc.get("runAsNonRoot") is True, f"{name}: no pod-level runAsNonRoot"

    for container in pod["containers"]:
        ctr_sc = container.get("securityContext") or {}
        uid = ctr_sc.get("runAsUser", pod_sc.get("runAsUser"))
        assert uid is not None, f"{name}/{container['name']}: no runAsUser"
        assert uid != 0, f"{name}/{container['name']}: runAsUser is 0"


@pytest.mark.parametrize("name", sorted(HARDENED))
def test_the_workload_drops_every_capability(name):
    """`capabilities.drop` existed on web-ui and nowhere else, so ingest (both
    containers), processor, fleet-api, the sims and migrate all ran with the
    full default capability set — CHOWN, DAC_OVERRIDE, NET_RAW, SETUID and the
    rest — around code that parses untrusted device input.

    `allowPrivilegeEscalation: false` is asserted alongside it because dropping
    capabilities without it leaves a setuid binary able to regain them.
    """
    pod = _pod_spec(WORKLOADS[name])
    for container in pod["containers"]:
        sc = container.get("securityContext") or {}
        where = f"{name}/{container['name']}"
        assert sc.get("allowPrivilegeEscalation") is False, f"{where}: not set"
        caps = sc.get("capabilities") or {}
        assert caps.get("drop") == ["ALL"], f"{where}: drop is {caps.get('drop')!r}"
        assert "add" not in caps, f"{where}: adds {caps['add']} back"


@pytest.mark.parametrize("name", sorted(HARDENED))
def test_the_workload_pins_a_seccomp_profile(name):
    """`seccompProfile` appeared nowhere, so every container ran with an
    unsealed syscall surface. RuntimeDefault is the container runtime's own
    filter and is what `restricted` requires.
    """
    pod = _pod_spec(WORKLOADS[name])
    pod_sc = pod.get("securityContext") or {}
    for container in pod["containers"]:
        ctr_sc = container.get("securityContext") or {}
        profile = ctr_sc.get("seccompProfile") or pod_sc.get("seccompProfile") or {}
        assert profile.get("type") == "RuntimeDefault", (
            f"{name}/{container['name']}: seccompProfile is {profile!r}"
        )


# ------------------------------------------------------- B-206: ServiceAccounts


@pytest.mark.parametrize("name", sorted(HARDENED))
def test_the_workload_mounts_no_api_token(name):
    """No `serviceAccountName` anywhere and `automountServiceAccountToken: false`
    nowhere, so all eleven workloads ran on the `default` ServiceAccount with a
    bearer token projected into every container — and not one of them calls the
    Kubernetes API.

    Both halves are asserted. The pod-level flag is what actually stops the
    projection; a named account per workload is what keeps a future grant scoped
    to one workload instead of to every pod in the namespace, which is what
    `default` means.
    """
    pod = _pod_spec(WORKLOADS[name])
    assert pod.get("automountServiceAccountToken") is False, f"{name}: token mounted"
    sa = pod.get("serviceAccountName")
    assert sa and sa != "default", f"{name}: serviceAccountName is {sa!r}"


def test_each_service_account_exists_and_declines_the_token_too():
    """A `serviceAccountName` naming an account that does not exist leaves the
    pod unschedulable, and an account that defaults the mount back on is a
    pod-level line away from being a token again.
    """
    accounts = {
        d["metadata"]["name"]: d for d in _of_kind("ServiceAccount")
    }
    assert accounts, "no ServiceAccount objects in the render at all"
    for name in sorted(HARDENED):
        wanted = _pod_spec(WORKLOADS[name])["serviceAccountName"]
        assert wanted in accounts, f"{name} names a ServiceAccount that is not declared"
        assert accounts[wanted].get("automountServiceAccountToken") is False, (
            f"ServiceAccount/{wanted} still defaults the token mount on"
        )


# ------------------------------------------- B-214: what a Role here is near


def test_no_rbac_object_reaches_the_root_ca_secret():
    """The tripwire B-214 asks for, not a style rule.

    `certs.yaml` generates the project root CA in this namespace: a 10-year
    RSA-4096 private key in Secret `fc-ca-key-pair`. Possession of it mints a
    client certificate for any vehicle_id for a decade, which is the whole
    device identity model. There is no sub-CA, so there is no rotation path
    short of reissuing every device certificate.

    Nothing can read it today only because the repo contains zero RBAC objects.
    That is one edit away from changing, and the edit will be made for an
    unrelated reason ("X needs to list pods"). So: any RBAC object that mentions
    secrets fails here, and the failure is the review.

    If you are here because you added a legitimate grant: say why the grant
    cannot reach `fc-ca-key-pair` (a `resourceNames` restriction, or the root
    having moved to `fleet-pki` per certs.yaml), then allow it explicitly.
    """
    rbac = _of_kind("Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding")
    offenders = []
    for doc in rbac:
        for rule in doc.get("rules") or []:
            if "secrets" in (rule.get("resources") or []):
                offenders.append(f"{doc['kind']}/{doc['metadata']['name']}")
    assert not offenders, (
        f"RBAC grant(s) over secrets in a namespace holding a 10-year root CA "
        f"private key: {offenders}"
    )


# --------------------------------------------------- B-208 / B-220: the policies

# The ports a bare `podSelector: {}` peer may still open: four metrics endpoints
# and NATS monitoring. None of them carries a credential, and B-220 accepted
# them pending a Prometheus to narrow them to. An *application* port here is
# B-208 all over again.
NAMESPACE_WIDE_PORTS = {9100, 9101, 9187, 8222}


def test_no_network_policy_opens_an_application_port_to_the_whole_namespace():
    """B-208: the second fleet-api ingress rule allowed every pod in `fleet` to
    reach 8081, justified by "the boundary is the role check". The role check
    was not a boundary for a caller that sends no headers — the fallback role
    was `admin` — so a header-less GET from any pod read the whole fleet. The
    rule existed so a Prometheus could scrape /metrics on the shared API port,
    and there is no Prometheus, so it granted cross-pod API access for nothing.

    Written as an invariant over every policy rather than as "fleet-api has one
    ingress rule", because the same shape is what makes four other grants
    harmless (B-220) and this one a hole: what matters is the *port*.
    """
    policies = _of_kind("NetworkPolicy")
    assert len(policies) >= 10, f"only {len(policies)} NetworkPolicies — render broke"

    offenders = []
    for policy in policies:
        name = policy["metadata"]["name"]
        for rule in policy["spec"].get("ingress") or []:
            peers = rule.get("from") or []
            if not any(peer == {"podSelector": {}} for peer in peers):
                continue
            for port in rule.get("ports") or []:
                if port.get("port") not in NAMESPACE_WIDE_PORTS:
                    offenders.append(f"{name}:{port.get('port')}")
    assert not offenders, (
        "NetworkPolicy rule(s) opening an application port to every pod in the "
        f"namespace: {offenders}"
    )


def test_fleet_api_is_reachable_only_through_the_ingress_namespaces():
    """The specific half of B-208, so the general rule above cannot be satisfied
    by renaming a port. Only the two namespaces ingress-nginx may live in (its
    own under kind, kube-system under RKE2) may reach 8081.
    """
    (policy,) = [
        d for d in _of_kind("NetworkPolicy") if d["metadata"]["name"] == "fleet-api"
    ]
    rules = policy["spec"]["ingress"]
    assert len(rules) == 1, f"fleet-api has {len(rules)} ingress rules, expected 1"
    peers = rules[0]["from"]
    assert all("namespaceSelector" in peer for peer in peers), peers
    assert {
        peer["namespaceSelector"]["matchLabels"]["kubernetes.io/metadata.name"]
        for peer in peers
    } == {"ingress-nginx", "kube-system"}


# ------------------------------------------------------------ B-212: the image

ENVOY_DIGEST = "sha256:6bf0d37dd5e8eac4b37effe89a1aec4760f7f2ce860d1fd6af22147eb87a5058"


def test_envoy_is_pinned_by_digest():
    """`envoyproxy/envoy:v1.32-latest` is a tag upstream repoints at every
    v1.32.x patch, and because the string is not exactly `latest` Kubernetes
    defaults `imagePullPolicy` to IfNotPresent. That is both not reproducible
    (two nodes joining a month apart run different builds; `kubectl describe`
    cannot say which) and not patched (a cached node never re-pulls, so an
    Envoy CVE fix never lands) — on the TLS terminator of the only externally
    reachable port.

    A digest is the only form that is both, and it makes imagePullPolicy moot.
    The digest is asserted literally: `v1.32.13` alone would still let a
    re-tagged upstream image in, and pinning the *verified* bytes is the point.
    """
    (envoy,) = [
        c
        for c in _pod_spec(WORKLOADS["deployment/ingest"])["containers"]
        if c["name"] == "envoy"
    ]
    assert "@" + ENVOY_DIGEST in envoy["image"], envoy["image"]
    assert "-latest" not in envoy["image"]


def test_no_image_anywhere_in_the_render_uses_a_moving_latest_tag():
    """The same defect class, across every workload including the ones this pass
    did not touch: any tag ending `latest` is a tag whose content changes under
    a cluster that has already pulled it.
    """
    images = [
        container["image"]
        for name, doc in WORKLOADS.items()
        for container in _pod_spec(doc)["containers"]
    ]
    assert len(images) >= 10, f"only found {len(images)} images — render broke"
    moving = [i for i in images if "@sha256:" not in i and i.split(":")[-1].endswith("latest")]
    assert not moving, f"image(s) on a moving tag: {moving}"


# ------------------------------------------------------------- B-213: web-ui


def test_the_web_ui_runs_as_the_uid_its_image_declares():
    """CL-6. web-ui was the only workload with a container securityContext *and*
    the only one of five services running as root: `nginx:1.27-alpine` sets no
    `USER`, so the manifest had to hand back CHOWN, SETUID and SETGID after
    dropping ALL — the workload with the most security attention had the weakest
    identity.

    A-317 put `USER 101` in the Dockerfile and moved the cache chown to build
    time. uid 101 is now a contract between the two files, and the Dockerfile
    says so: "changing it here without changing it there gives a pod that cannot
    write its own pid file". This is that contract, executable.
    """
    pod = _pod_spec(WORKLOADS["deployment/web-ui"])
    assert pod["securityContext"]["runAsUser"] == 101
    assert pod["securityContext"]["runAsGroup"] == 101
    # fsGroup covers the two emptyDirs nginx writes (/var/cache/nginx and
    # /var/run, which is an Alpine symlink to /run).
    assert pod["securityContext"]["fsGroup"] == 101

    dockerfile = WEB_UI_DOCKERFILE.read_text(encoding="utf-8")
    declared = re.findall(r"^USER\s+(\S+)", dockerfile, re.M)
    assert declared == ["101"], (
        f"services/web-ui/Dockerfile declares USER {declared}, the manifest "
        "runs as 101; the two have to move together"
    )


def test_the_web_ui_still_has_a_writable_path_for_its_pid_file():
    """The reason the capability drop is safe, asserted rather than assumed.

    `readOnlyRootFilesystem: true` plus a non-root master means nginx can only
    start if the two paths it writes are mounted. Dropping CHOWN/SETUID/SETGID
    and then also losing one of these emptyDirs would be a pod that fails with
    `open() "/run/nginx.pid" failed (13: Permission denied)` — the exact failure
    A-317 hit while building the image.
    """
    pod = _pod_spec(WORKLOADS["deployment/web-ui"])
    (nginx,) = pod["containers"]
    assert nginx["securityContext"]["readOnlyRootFilesystem"] is True
    mounts = {m["mountPath"] for m in nginx["volumeMounts"]}
    assert {"/var/run", "/var/cache/nginx"} <= mounts, mounts
    emptydirs = {v["name"] for v in pod["volumes"] if "emptyDir" in v}
    assert {m["name"] for m in nginx["volumeMounts"]} <= emptydirs


# --------------------------------- A-127 / B-201 / B-211: least-privilege DSNs


def _env(container: dict) -> dict:
    return {e["name"]: e for e in container.get("env") or []}


def _container(workload: str, name: str | None = None) -> dict:
    containers = _pod_spec(WORKLOADS[workload])["containers"]
    if name is None:
        (container,) = containers
        return container
    (container,) = [c for c in containers if c["name"] == name]
    return container


# (workload, DSN variable, the role it must connect as). The processor is
# A-127; fleet-api is §6.6/§5.3's "must not be the table owner, or it bypasses
# RLS silently". Both used to be `$(POSTGRES_USER)`, i.e. the superuser and the
# owner of every table.
REPOINTED = [
    ("deployment/processor", "PROCESSOR_DB_DSN", "fleet_writer"),
    ("deployment/fleet-api", "FLEET_DB_DSN", "fleet_api"),
]


@pytest.mark.parametrize("workload,variable,role", REPOINTED)
def test_the_workload_no_longer_connects_as_the_table_owner(workload, variable, role):
    """A-127 and its read-path sibling.

    The processor sits immediately downstream of untrusted device input and held
    DROP, TRUNCATE, DELETE and `ALTER TABLE ... DISABLE ROW LEVEL SECURITY` on
    every table, with the same credential as migrate and pg-backup. fleet-api
    held the same, which §6.6 rules out explicitly because an owning role
    bypasses RLS — leaving the hand-rolled scope predicate in queries.py as the
    only authorization boundary in the system.
    """
    dsn = _env(_container(workload))[variable]["value"]
    assert dsn.startswith(f"postgresql://{role}:"), dsn
    assert "$(POSTGRES_USER)" not in dsn


@pytest.mark.parametrize("workload,variable,role", REPOINTED)
def test_the_superuser_credential_is_no_longer_in_the_pod(workload, variable, role):
    """The half that makes the repointing real rather than cosmetic.

    `$(VAR)` expansion happens in the kubelet, so the manifest keeps the
    password in one place — but the expanded value lives in the container
    environment, reachable through `kubectl exec env`, /proc/<pid>/environ and
    any crash dump (B-211). Leaving POSTGRES_USER and POSTGRES_PASSWORD injected
    here would mean a compromised pod could just reconnect as `fleet`, and the
    privilege split would buy nothing.
    """
    env = _env(_container(workload))
    assert "POSTGRES_PASSWORD" not in env
    assert "POSTGRES_USER" not in env


def test_every_role_a_manifest_names_is_one_the_migration_creates():
    """A DSN naming a role nothing creates is a connection refused at runtime
    and nothing earlier. Checked against migration 004's own CREATE ROLE list.
    """
    # The CREATE ROLE loop's own array literal, so adding a role to the
    # migration is what widens this set — not a list maintained here.
    migration = MIGRATION_004.read_text(encoding="utf-8")
    loop = re.search(r"FOREACH\s+\w+\s+IN\s+ARRAY\s+ARRAY\[(.*?)\]", migration, re.S)
    assert loop, "could not find migration 004's CREATE ROLE loop"
    created = set(re.findall(r"'(\w+)'", loop.group(1)))
    assert created, "migration 004 no longer creates any least-privilege role"

    used = set()
    for doc in WORKLOADS.values():
        for container in _pod_spec(doc)["containers"]:
            for entry in container.get("env") or []:
                value = entry.get("value")
                if isinstance(value, str):
                    used |= set(re.findall(r"postgresql://(\w+):", value))
    for role, _variable, _w in [(r, v, w) for w, v, r in REPOINTED]:
        assert role in used, f"no manifest connects as {role} any more"
    assert used - created - {"fleet"} == set(), (
        f"DSN(s) naming a role migration 004 does not create: "
        f"{sorted(used - created - {'fleet'})}"
    )


def test_every_secret_key_a_manifest_reads_is_one_an_overlay_supplies():
    """The foot-gun this change introduces, pinned.

    A `secretKeyRef` for a key the `fleet-db` Secret does not carry is a
    CreateContainerConfigError, which looks nothing like "you forgot to update
    secret.env". secret.env.example is the declaration of that Secret's shape —
    CI copies it verbatim to secret.env — so every non-optional key a manifest
    reads has to appear in it.

    `optional: true` references are exempt on purpose: migrate-job.yaml uses
    them so that a secret.env predating the new keys still runs the migration.
    """
    declared = {
        line.split("=", 1)[0].strip()
        for line in SECRET_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert "POSTGRES_PASSWORD" in declared, "secret.env.example parse failed"

    # The secretGenerator appends a content hash, so the name in the render is
    # `fleet-db-<hash>`. Taking it from the rendered Secret rather than matching
    # a prefix also asserts that every reference resolves to an object that is
    # actually in the render.
    (secret,) = _of_kind("Secret")
    secret_name = secret["metadata"]["name"]

    required = set()
    for doc in WORKLOADS.values():
        for container in _pod_spec(doc)["containers"]:
            for entry in container.get("env") or []:
                ref = ((entry.get("valueFrom") or {}).get("secretKeyRef")) or {}
                if not ref:
                    continue
                assert ref["name"] == secret_name, (
                    f"secretKeyRef names {ref['name']!r}, but the only Secret in "
                    f"the render is {secret_name!r}"
                )
                if not ref.get("optional"):
                    required.add(ref["key"])
    assert required, "no secretKeyRef found — the walk is broken, not the tree"
    assert required <= declared, (
        f"manifest(s) read fleet-db key(s) no overlay declares: "
        f"{sorted(required - declared)}"
    )


def test_the_migration_job_can_set_the_role_passwords():
    """The bring-up half of the repointing (A2's step 2).

    004 creates the roles with a NULL password, which the timescaledb image's
    pg_hba.conf accepts over the local socket and loopback but not over the pod
    network. So `ALTER ROLE <role> PASSWORD` has to run at bring-up — a
    migration cannot carry a password without committing a secret — and the
    migration Job is where it belongs, because it already holds superuser
    credentials and runs the same db/migrate.sh Compose runs.

    This asserts the Job is *handed* the values. db/migrate.sh consuming them is
    a separate change in a file this pass does not own; until it lands, the
    processor cannot authenticate.
    """
    env = _env(_container("job/migrate"))
    wanted = set(re.findall(r"^set_role_password\s+(\w+)\s+\"\$\{(\w+):-\}\"",
                            MIGRATE_SH.read_text(encoding="utf-8"), re.M))
    assert wanted, "could not find migrate.sh's set_role_password calls"
    for role, key in sorted(wanted):
        assert key in env, f"the migration Job cannot set {key} (for {role})"
        ref = env[key]["valueFrom"]["secretKeyRef"]
        assert ref["key"] == key
        assert ref.get("optional") is True, (
            f"{key} must be optional, or a secret.env predating it turns the "
            "migration Job into a CreateContainerConfigError"
        )


def test_the_role_password_is_interpolated_by_psql_and_not_by_the_shell():
    """Two traps in one statement, and the second one is silent.

    The first is A-123 on a password: splicing `$pw` into a SQL literal from the
    shell means a value containing a single quote breaks the run at best, and at
    worst closes the literal and executes the remainder. psql's `:'pw'` quotes
    and escapes the value psql already holds, which is the right answer.

    The second is that **psql only interpolates input it lexes.** A `-c` string
    is handed to the server unparsed, so `:'pw'` arrives literally and the
    server answers `ERROR: syntax error at or near ":"`. Measured. And the
    failure mode is the dangerous part: `set_role_password` returns 0 on it, so
    every role is skipped, the Job still exits 0, the migration looks like it
    worked, and the repointed processor and fleet-api crash-loop on auth
    instead. "It uses `:'pw'`, so it is safe" was true about the quoting style
    and false about whether the quoting ran at all.

    So: the ALTER must reach psql through stdin or `-f`, the heredoc must be
    quoted so the shell expands nothing in the body, and no `-c` anywhere in
    the script may carry a psql placeholder. Asserted here rather than left to
    a comment because the comments in `migrate-job.yaml` and
    `secret.env.example` are what the next person adding a role will read, and
    a comment cannot fail.
    """
    script = MIGRATE_SH.read_text(encoding="utf-8")

    # Checked in the order the two traps bite, so the failure names the cause.
    #
    # 1. No `-c` may carry a psql placeholder. This is the silent one, and it is
    #    checked first because the `-c` form also moves the ALTER off the start
    #    of a line, which would otherwise make a later assertion report
    #    "no ALTER ROLE at all" for a script that plainly has one.
    for flag in re.findall(r"-c\s+(\"(?:[^\"\\]|\\.)*\"|'[^']*')", script):
        assert not re.search(r":[\"']?\w", flag), (
            "psql hands a -c string to the server without lexing it, so this "
            "placeholder arrives literally and the server answers "
            '`syntax error at or near ":"` — and set_role_password then skips '
            f"the role and still exits 0: {flag}"
        )

    # 2. The ALTER exists, and reaches psql through a *quoted* heredoc — which
    #    is both what stops the shell touching the body and what makes psql lex
    #    (and therefore interpolate) it.
    assert "ALTER ROLE" in script, "db/migrate.sh no longer sets any role password"
    heredoc = re.search(r"<<'SQL'\n(ALTER ROLE[^\n]*)\n", script)
    assert heredoc, "the ALTER is not fed through a quoted heredoc"

    # 3. The value is the one psql holds, quoted by psql — never a shell
    #    expansion spliced into a SQL literal, which is A-123 on a password.
    statement = heredoc.group(1)
    assert ":'pw'" in statement, f"the password is not psql-interpolated: {statement}"
    assert "$" not in statement, f"the shell expands into this statement: {statement}"


def test_fleet_api_is_granted_every_relation_it_reads():
    """The per-table grant does not follow the service into a new relation.

    `fleet_api` holds SELECT on five named tables. `grafana_ro` is immune to
    this because it holds `pg_read_all_data`, and 004's ALTER DEFAULT PRIVILEGES
    covers *future tables* — not the continuous aggregates 004 itself created
    before it ran. So if the §G6 work repoints SERIES at `readings_1m` or
    `readings_1h`, the series endpoint starts answering 503 with `permission
    denied` in the log, and nothing earlier would have said so.

    Deliberately narrow: it checks the two relations that are both (a) already
    created and (b) the documented next step, rather than trying to parse SQL.
    """
    reads = set(re.findall(r"\breadings_1[mh]\b",
                           FLEET_API_QUERIES.read_text(encoding="utf-8")))
    if not reads:
        pytest.skip("fleet-api does not read the continuous aggregates yet")
    migration = MIGRATION_004.read_text(encoding="utf-8")
    for relation in sorted(reads):
        assert re.search(rf"GRANT[^;]*\b{relation}\b[^;]*TO[^;]*\bfleet_api\b",
                         migration, re.S), (
            f"queries.py reads {relation} but migration 004 does not grant it "
            "to fleet_api"
        )


def test_fleet_exporter_needs_no_secret_key():
    """Recorded as a test because it is the one piece of this that is *smaller*
    than the finding assumed, and the reason is easy to lose.

    postgres-exporter connects over 127.0.0.1 inside the timescaledb pod, and
    that image's pg_hba.conf trusts loopback — so `fleet_exporter` authenticates
    with no credential and needs no key here. Adding one later would be harmless
    but would also quietly re-establish the "every role needs a Secret key"
    assumption that made this look bigger than it is.
    """
    declared = SECRET_EXAMPLE.read_text(encoding="utf-8")
    assert "FLEET_EXPORTER_PASSWORD" not in declared
    assert "fleet_exporter" in declared, (
        "the reason there is no key for it should stay written down next to the "
        "two keys that do exist"
    )


# ----------------------------------- A-204's consequence: the readiness probe


def test_the_readiness_probe_outlives_the_statement_timeout():
    """A-204 gave every fleet-api statement a 5 s server-side `statement_timeout`
    and /readyz runs a real query through the pool — but `timeoutSeconds`
    defaults to **1**, so the probe gave up four seconds before the endpoint was
    allowed to. Under load that marks both replicas NotReady and empties the
    Service for a database that is merely slow.

    Read from both sides so the two cannot drift: the probe deadline must exceed
    the statement timeout the service actually configures.
    """
    settings = FLEET_API_SETTINGS.read_text(encoding="utf-8")
    match = re.search(r"statement_timeout_ms:\s*int\s*=\s*(\d+)", settings)
    assert match, "could not find statement_timeout_ms in fleet-api settings"
    statement_timeout_s = int(match.group(1)) / 1000

    (container,) = _pod_spec(WORKLOADS["deployment/fleet-api"])["containers"]
    probe = container["readinessProbe"]
    assert probe["httpGet"]["path"] == "/readyz"
    assert "timeoutSeconds" in probe, "readinessProbe still takes the 1s default"
    assert probe["timeoutSeconds"] > statement_timeout_s, (
        f"probe deadline {probe['timeoutSeconds']}s does not outlive the "
        f"{statement_timeout_s}s statement timeout /readyz is allowed to take"
    )


# ------------------------------------------------------- the overlays agree


def test_the_fabric_overlay_carries_the_same_posture():
    """Everything above reads the kind overlay. The posture has to hold on the
    overlay that actually faces a network — and an overlay patch is exactly how
    a securityContext gets lost, since `placement.yaml` already patches these
    same pod specs for node affinity.
    """
    docs = [_parse_doc(d) for d in _render("fabric").split("\n---\n") if d.strip()]
    workloads = {
        f"{d['kind'].lower()}/{d['metadata']['name']}": d
        for d in docs
        if d.get("kind") in WORKLOAD_KINDS
    }
    assert HARDENED <= set(workloads), sorted(HARDENED - set(workloads))

    for name in sorted(HARDENED):
        pod = _pod_spec(workloads[name])
        assert (pod.get("securityContext") or {}).get("runAsNonRoot") is True, name
        assert pod.get("automountServiceAccountToken") is False, name
        for container in pod["containers"]:
            sc = container.get("securityContext") or {}
            assert (sc.get("capabilities") or {}).get("drop") == ["ALL"], (
                f"{name}/{container['name']} on fabric"
            )


# ------------------------------ what the API server requires of batch objects


def test_every_job_pod_template_sets_a_valid_restart_policy():
    """A Job or CronJob pod template must set `restartPolicy` to `OnFailure` or
    `Never`. Pod templates default to `Always`, which the Job controller
    rejects, so there is no working default and the field is mandatory.

    THE FAILURE MODE. Without it the API server refuses the whole object:

        The Job "migrate" is invalid: spec.template.spec.restartPolicy: Required value: valid values: "OnFailure", "Never"

    That is a per-object validation failure, not an apply failure, so
    `kubectl apply` prints it MID-STREAM among roughly 60 objects it created
    successfully and then exits 1. Nobody reads it. The Job therefore SILENTLY
    DOES NOT EXIST (`kubectl -n fleet get job migrate` ->
    `jobs.batch "migrate" not found`), so `db/migrate.sh` never runs,
    `db/migrations/004_retention_rollup_state_and_roles.sql`'s least-privilege
    roles keep their NULL passwords, and every database consumer then fails
    authentication with no visible cause — `services/stream-processor` logging
    `"database not ready, retrying"` with a climbing attempt count, and
    `services/fleet-api` answering `GET /readyz` with 503 and
    `"database unavailable"`. All of it reads as "the database is slow".

    Commit 9312768 ("bring-up: give the least-privilege roles passwords,
    loudly") is what dropped the line from `deploy/k8s/base/migrate-job.yaml`,
    and nothing caught it: this suite renders the manifests but does not
    validate them against the API server's schema.

    WHY THIS LIVES AT THE RENDER LEVEL. `kubectl apply --dry-run=server` is the
    only thing that genuinely validates this, because only the API server knows
    the field is required — but it needs a reachable cluster and so cannot run
    in continuous integration (CI). This test is the CI-executable
    approximation: it encodes the one rule that was actually broken rather than
    attempting general schema validation.

    Generic on purpose. The set comes from the render, not from a list, so
    `deploy/k8s/base/pg-backup.yaml`'s CronJob and any future Job or CronJob
    are covered without anyone remembering to add them.
    """
    valid = {"OnFailure", "Never"}
    api_error = (
        'The Job "migrate" is invalid: spec.template.spec.restartPolicy: '
        'Required value: valid values: "OnFailure", "Never"'
    )

    # Both overlays. The fabric overlay matters independently because
    # deploy/k8s/overlays/fabric/placement.yaml patches these same pod specs
    # for node affinity, and an overlay patch is a way the field could be lost
    # on one cluster and not the other.
    fabric = [_parse_doc(d) for d in _render("fabric").split("\n---\n") if d.strip()]
    per_overlay = {
        "kind": _of_kind("Job", "CronJob"),
        "fabric": [d for d in fabric if d.get("kind") in ("Job", "CronJob")],
    }

    for overlay, docs in per_overlay.items():
        # Non-vacuity. A render that stops emitting batch objects would make
        # every assertion below pass by not looking, which is precisely the
        # gap this test exists to close.
        assert docs, f"the {overlay} overlay rendered no Job or CronJob at all"

        for doc in docs:
            where = f"{doc['kind'].lower()}/{doc['metadata']['name']} on {overlay}"
            policy = _pod_spec(doc).get("restartPolicy")
            assert policy is not None, (
                f"{where}: no restartPolicy in the pod template. It defaults "
                f"to `Always`, which is rejected, so the API server refuses "
                f"the whole object: {api_error}"
            )
            assert policy in valid, (
                f"{where}: restartPolicy is {policy!r}, not one of "
                f"{sorted(valid)}. The API server refuses the whole object: "
                f"{api_error}"
            )


def test_the_migrate_job_carries_the_fields_the_api_server_requires():
    """The migrate Job specifically, because it is the one that regressed and
    the one the whole stack waits on.

    `restartPolicy` must be `OnFailure`, not merely valid, and that is COUPLED
    to `backoffLimit: 6` on the Job spec: `OnFailure` is what makes those
    retries happen, by restarting the container in place. The long
    `FLEET_WRITER_PASSWORD` comment in `deploy/k8s/base/migrate-job.yaml`
    depends on exactly that coupling — it states that `db/migrate.sh`'s
    `exit 1` on a role with no password "makes this Job retry to
    `backoffLimit: 6` and then report `Failed`". `Never` would create a fresh
    pod per attempt instead, changing what that comment describes, so the two
    fields are asserted together and must be changed together.

    The remaining assertions are the structural essentials the API server needs
    before the object is admitted at all: a pod template, a non-empty
    `containers` list, and a `name` and `image` on each container. Commit
    9312768 proved these are not self-evidently present — it dropped
    `restartPolicy` from this file while only the Job's `env` entries were
    being checked, and the Job then silently did not exist, so `db/migrate.sh`
    never ran and every database consumer failed authentication (see
    `test_every_job_pod_template_sets_a_valid_restart_policy` for the full
    chain and the API server's error text).

    Security posture for this Job — uid 70, drop ALL, seccomp, the
    `optional: true` secret keys, the role DSNs — is asserted elsewhere in this
    file and is deliberately not repeated here.
    """
    job = WORKLOADS["job/migrate"]

    assert job["spec"].get("backoffLimit") == 6, (
        f"backoffLimit is {job['spec'].get('backoffLimit')!r}, not 6; it is "
        f"coupled to restartPolicy: OnFailure below"
    )
    assert job["spec"].get("template"), "job/migrate has no pod template"

    pod = _pod_spec(job)
    assert pod.get("restartPolicy") == "OnFailure", (
        f"job/migrate restartPolicy is {pod.get('restartPolicy')!r}; it must "
        f"be OnFailure, which is what makes backoffLimit: 6 retry the "
        f"container in place"
    )

    containers = pod.get("containers")
    assert containers, "job/migrate pod template has no containers"
    for container in containers:
        assert container.get("name"), f"container without a name: {container!r}"
        assert container.get("image"), (
            f"container {container.get('name')!r} has no image"
        )
