"""Grafana exposure: cluster CL-1.

Findings covered: **B-201** (anonymous Org Admin over a datasource
authenticating as the Postgres superuser and table owner), **A-201** parts 2-4
(the dashboard half — Wave 1 closed the browser half in `app.js`), **B-210** (no
owner predicate on any panel), **B-211** (the datasource's role), **B-221**
(`GF_SECURITY_ALLOW_EMBEDDING` is not scoped to an origin, and the Ingress routes
`/grafana` straight to Grafana so the web-ui nginx's CSP never applies),
**B-215** (eight panels against raw `readings` on a 5 s refresh), **B-225**
(`allowUiUpdates`), **B-114** (the datasource has no `maxOpenConns`), and the
Grafana half of **B-106**.

**Why some assertions read the render and others read the file.** The env vars
are read from `kubectl kustomize overlays/kind`, because a securityContext or an
env var can be removed by an overlay patch and `deploy/k8s/base/grafana.yaml`
would then assert what was written rather than what ships. The dashboards and
the provisioning files are read directly, because they are mounted verbatim from
those paths in both environments — the ConfigMap generator is what guarantees
there is only one copy, so the file *is* what ships.

**The headline test is `test_every_rawsql_panel_carries_an_owner_predicate`.** It
is the one assertion that would have caught B-210 and A-201 together: eight
panels authored with no owner predicate at all, framed into a per-owner vehicle
page. Everything else in this file is narrower than that.

The dashboards are JSON, so no YAML parser is needed here. `test_monitoring.py`
has the one this suite uses for YAML, and the reason it exists at all is that
PyYAML is absent and must not be installed (`00-inventory.md` §4).
"""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
GRAFANA = ROOT / "deploy" / "grafana"
DASHBOARDS = GRAFANA / "dashboards"
FLEET_OVERVIEW = DASHBOARDS / "fleet-overview.json"
PIPELINE_HEALTH = DASHBOARDS / "pipeline-health.json"
DS_TIMESCALE = GRAFANA / "provisioning" / "datasources" / "timescaledb.yml"
DS_PROMETHEUS = GRAFANA / "provisioning" / "datasources" / "prometheus.yml"
DASHBOARD_PROVIDER = GRAFANA / "provisioning" / "dashboards" / "dashboards.yml"
MIGRATION_004 = ROOT / "db" / "migrations" / "004_retention_rollup_state_and_roles.sql"
SECRET_EXAMPLE = ROOT / "deploy" / "k8s" / "overlays" / "kind" / "secret.env.example"
INGRESS = ROOT / "deploy" / "k8s" / "base" / "ingress.yaml"


# --------------------------------------------------------------------- render


def _render(overlay: str) -> str:
    if shutil.which("kubectl") is None:
        pytest.skip("kubectl not on PATH")
    result = subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(ROOT / "deploy" / "k8s" / "overlays" / overlay)],
        cwd=ROOT, text=True, capture_output=True, timeout=180,
    )
    if result.returncode != 0:
        pytest.skip(f"kubectl kustomize failed: {result.stderr[:300]}")
    return result.stdout


_RENDERED = _render("kind")


def _doc(kind: str, name: str) -> str:
    """One rendered document's text, by kind and metadata.name.

    Text rather than structure because every assertion below is about an env
    entry, and kustomize emits those as a flat, predictable block. The
    structural parser lives in test_monitoring.py where structure is what
    matters.
    """
    for doc in _RENDERED.split("\n---\n"):
        if re.search(rf"^kind: {kind}$", doc, re.M) and re.search(
            rf"^  name: {name}$", doc, re.M
        ):
            return doc
    raise AssertionError(f"{kind}/{name} is not in the rendered kind overlay")


GRAFANA_DOC = _doc("Deployment", "grafana")


def _env_literals(doc: str) -> dict[str, str]:
    """`{VAR: value}` for every env entry with a literal `value:`."""
    return dict(
        re.findall(r"- name: ([A-Z0-9_]+)\n\s+value: (.*)", doc)
    )


def _env_secret_keys(doc: str) -> dict[str, str]:
    """`{VAR: secret key}` for every env entry taken from a secretKeyRef."""
    found = {}
    for match in re.finditer(
        r"- name: ([A-Z0-9_]+)\n\s+valueFrom:\n\s+secretKeyRef:\n"
        r"(?:\s+\w+: .*\n)*?\s+key: (\S+)",
        doc,
    ):
        found[match.group(1)] = match.group(2)
    return found


GRAFANA_ENV = _env_literals(GRAFANA_DOC)
GRAFANA_SECRETS = _env_secret_keys(GRAFANA_DOC)


def _logical_text(doc: str) -> str:
    """A rendered document with YAML's folding and quote-doubling undone.

    Needed for exactly one value. kustomize re-emits the CSP template as a
    *folded* single-quoted scalar: the line is wrapped at ~80 columns, each
    newline standing for a single space, and every internal `'` doubled. So the
    literal `frame-ancestors 'self'` does not appear anywhere in the rendered
    bytes, and a naive substring check on the render would report the directive
    missing when it is present — or, far worse, pass for the wrong reason after
    someone "fixed" the test by matching a fragment.

    Collapsing whitespace runs to one space reverses the fold exactly, because
    the policy itself contains no run of two spaces, and `''` -> `'` reverses
    the quoting. The base file is asserted separately and literally; this is the
    check that an overlay patch has not dropped the directive from what ships.
    """
    return re.sub(r"\s+", " ", doc).replace("''", "'")


GRAFANA_LOGICAL = _logical_text(GRAFANA_DOC)


def test_the_env_extraction_found_something():
    """Floor assertion. Every test below reads these two dicts, so a regex that
    silently matched nothing would make all of them pass by not looking."""
    assert "GF_AUTH_ANONYMOUS_ENABLED" in GRAFANA_ENV, GRAFANA_ENV
    assert GRAFANA_SECRETS, "no secretKeyRef env entries parsed out of grafana"


# ------------------------------------------------ B-201 / A-201: the role


def test_anonymous_grafana_is_a_viewer_not_an_admin():
    """The two-token half of B-201, which was the whole of its severity.

    `GF_AUTH_ANONYMOUS_ORG_ROLE: Admin` gave an unauthenticated visitor Grafana
    Org Admin, and Org Admin can open Explore and edit datasources — so, over a
    datasource connecting as the Postgres superuser and table owner, it was
    arbitrary SQL: `DROP TABLE readings` against an unreplicated tier,
    `COPY ... FROM PROGRAM` for command execution inside the timescaledb pod,
    and a complete bypass of the `owner_id` predicate that is this project's
    only authorization mechanism.

    Viewer costs the Stage 0 exit criterion nothing — a panel still renders for
    an anonymous browser with no manual steps after `up` — which is why this is
    a two-line fix rather than a staged one.
    """
    assert GRAFANA_ENV["GF_AUTH_ANONYMOUS_ORG_ROLE"] == "Viewer"
    # Basic auth stays off, so Viewer is the *only* role anything gets. If basic
    # auth were ever enabled without an admin password being managed, the
    # default `admin:admin` would be a second route to the same place.
    assert GRAFANA_ENV["GF_AUTH_BASIC_ENABLED"] == '"false"'


def test_a_viewer_cannot_be_handed_the_panel_editor_by_a_default():
    """Explore and the panel editor are Editor-and-above *by default*, and
    `viewers_can_edit` is the one setting that quietly hands them back.

    Pinned rather than inherited: the point of dropping to Viewer is that the
    query console is unreachable, and a default is not a control.
    """
    assert GRAFANA_ENV["GF_USERS_VIEWERS_CAN_EDIT"] == '"false"'


# ------------------------------------------- B-201 / B-211: the datasource role


def test_the_datasource_does_not_connect_as_the_table_owner():
    """B-211, and the half of B-201 that Viewer alone does **not** fix.

    In Grafana OSS a Viewer may still POST to `/api/ds/query` — that endpoint is
    how a dashboard fetches data — and for a SQL datasource the payload carries
    `rawSql`. So dropping the role removes the Explore UI and the datasource
    editor but not the ability to issue a query. What removes the *severity* is
    the role on the connection: `grafana_ro` holds `pg_read_all_data` and
    nothing else, so there is no DDL, no DML, no `COPY ... FROM PROGRAM` and no
    RLS-bypass-by-ownership left to reach.

    Asserted as "not ${FC_DB_USER}" as well as "is grafana_ro", because the
    defect was an indirection: the file named a variable, and the variable was
    POSTGRES_USER.
    """
    text = DS_TIMESCALE.read_text(encoding="utf-8")
    body = "\n".join(
        line for line in text.splitlines() if not line.lstrip().startswith("#")
    )
    assert re.search(r"^\s+user:\s*grafana_ro\s*$", body, re.M), body
    assert "FC_DB_USER" not in body, (
        "the datasource still takes its role from an environment variable, so a "
        "stray value can put the table owner back on this connection"
    )


def test_the_grafana_pod_does_not_hold_the_superuser_password():
    """The half that makes the role split real rather than cosmetic.

    `$(VAR)` expansion happens in the kubelet, so the manifest stores the
    password once — but the expanded value lives in this container's
    environment, reachable through `kubectl exec env`, /proc/<pid>/environ and
    any crash dump (B-211). If Grafana still held POSTGRES_PASSWORD, a
    compromised Grafana could simply reconnect as `fleet` and the read-only role
    would buy nothing.
    """
    assert GRAFANA_SECRETS.get("FC_DB_PASSWORD") == "GRAFANA_RO_PASSWORD", (
        f"FC_DB_PASSWORD comes from {GRAFANA_SECRETS.get('FC_DB_PASSWORD')!r}"
    )
    assert "POSTGRES_PASSWORD" not in GRAFANA_SECRETS.values()
    assert "POSTGRES_USER" not in GRAFANA_SECRETS.values()


def test_the_role_and_its_secret_key_both_exist():
    """A datasource naming a role nothing creates, or a key no overlay supplies,
    is a runtime failure and nothing earlier — `FATAL: password authentication
    failed` in one case and CreateContainerConfigError in the other, neither of
    which says "the migration did not run"."""
    assert "grafana_ro" in MIGRATION_004.read_text(encoding="utf-8")
    declared = {
        line.split("=", 1)[0].strip()
        for line in SECRET_EXAMPLE.read_text(encoding="utf-8").splitlines()
        if "=" in line and not line.lstrip().startswith("#")
    }
    assert "GRAFANA_RO_PASSWORD" in declared, sorted(declared)


# ---------------------------------------------------------- B-114: the pool


def test_the_datasource_caps_its_connection_pool():
    """Unset, `maxOpenConns` takes Grafana's own default of 100.

    B-005 measured this database's effective `max_connections` at **50**, not
    100 — `timescaledb-tune` derives it from the 4Gi memory limit. So a refresh
    storm across the dashboard could open more connections on its own than every
    other consumer combined, and at exhaustion the *processor* cannot open one:
    every batch naks, and A-101's retry budget starts running against data still
    in the buffer. A read-path setting becomes a write-path data-loss trigger.

    The budget this has to fit inside: processor 6 x 2 = 12, fleet-api 2 x 10 =
    20, pg-backup 1, migrate 1 = 34 of 50.
    """
    text = DS_TIMESCALE.read_text(encoding="utf-8")
    match = re.search(r"^\s+maxOpenConns:\s*(\d+)\s*$", text, re.M)
    assert match, "the datasource sets no maxOpenConns, so Grafana's default applies"
    assert 0 < int(match.group(1)) <= 8, match.group(1)
    assert re.search(r"^\s+maxIdleConns:\s*\d+\s*$", text, re.M)


# ------------------------------------------- B-221 / A-209: cross-origin framing


def test_grafana_refuses_to_be_framed_by_another_origin():
    """B-221, and the cluster half of A-209.

    `GF_SECURITY_ALLOW_EMBEDDING: "true"` disables `X-Frame-Options` *and*
    Grafana's framing CSP outright, and it is not scoped to an origin — so any
    site could frame `/grafana`. The web-ui nginx's `frame-ancestors 'self'`
    does not help, because the Ingress routes `/grafana` straight to the Grafana
    Service and never passes through that nginx. Combined with anonymous access
    on `localhost:30080`, a DNS-rebinding attack against that port defeats
    origin checks entirely.

    ALLOW_EMBEDDING has to stay on — it is what suppresses the blanket
    `X-Frame-Options: deny` that would make the web UI's own same-origin iframe
    render Grafana's refusal page — so the origin scoping comes from the CSP,
    which is per-origin where X-Frame-Options is not.

    `frame-ancestors` is asserted explicitly because Grafana's *default* CSP
    template does not contain that directive at all: enabling the CSP without
    also replacing the template would have looked like a fix and changed
    nothing.
    """
    assert GRAFANA_ENV["GF_SECURITY_ALLOW_EMBEDDING"] == '"true"'
    assert GRAFANA_ENV["GF_SECURITY_CONTENT_SECURITY_POLICY"] == '"true"'

    # The file, literally: this is the reviewable artifact and the one place the
    # policy is legible as a policy.
    source = (ROOT / "deploy" / "k8s" / "base" / "grafana.yaml").read_text(
        encoding="utf-8"
    )
    template = re.search(
        r"GF_SECURITY_CONTENT_SECURITY_POLICY_TEMPLATE\n\s+value: \"([^\"]+)\"",
        source,
    )
    assert template, "no CSP template set on the Grafana container"
    policy = template.group(1)

    assert "frame-ancestors 'self'" in policy, policy
    # And it must not be a policy that lets any origin back in by a side door.
    assert "frame-ancestors *" not in policy
    assert "default-src *" not in policy
    # The two things Grafana's own UI genuinely needs, so this test fails if
    # someone writes a policy that breaks the dashboard it protects.
    assert "script-src 'self'" in policy
    assert "$NONCE" in policy, (
        "Grafana substitutes $NONCE into script-src; without it the UI's own "
        "bootstrap script is blocked and every panel renders blank"
    )

    # And the same directive in what actually ships, so that an overlay patch
    # cannot drop it. See _logical_text for why this needs unfolding.
    assert "frame-ancestors 'self'" in GRAFANA_LOGICAL


def test_grafana_makes_no_outbound_request_the_policy_would_block():
    """Gravatar and the analytics phone-home are both external origins, and the
    namespace is default-deny egress with no internet route — so leaving them on
    produces a hang on every page load, not a feature. Turning them off is also
    what lets `connect-src` and `img-src` stay at `'self'`."""
    assert GRAFANA_ENV["GF_SECURITY_DISABLE_GRAVATAR"] == '"true"'
    assert GRAFANA_ENV["GF_ANALYTICS_REPORTING_ENABLED"] == '"false"'
    assert GRAFANA_ENV["GF_ANALYTICS_CHECK_FOR_UPDATES"] == '"false"'
    # Grafana's default CSP template names grafana.com in connect-src and `*` in
    # img-src. Both are removed here, which is only safe *because* the two
    # settings above are off.
    assert "grafana.com" not in GRAFANA_LOGICAL
    assert "img-src * " not in GRAFANA_LOGICAL


# -------------------------------------------------------- B-225: UI updates


def test_provisioned_dashboards_cannot_be_rewritten_from_the_browser():
    """B-225. `allowUiUpdates: true` contradicted the provisioning file's own
    first sentence: an anonymous Admin could rewrite these dashboards, the change
    persisted in Grafana's SQLite until the pod restarted, and `state` is an
    emptyDir — so the edit vanished on the next rollout with nothing to explain
    where it went. With `updateIntervalSeconds: 10` the provisioner re-read the
    file every ten seconds, so a UI edit and the committed file fought.
    """
    provider = DASHBOARD_PROVIDER.read_text(encoding="utf-8")
    assert re.search(r"^\s+allowUiUpdates:\s*false\s*$", provider, re.M), provider

    for path in (FLEET_OVERVIEW, PIPELINE_HEALTH):
        dashboard = json.loads(path.read_text(encoding="utf-8"))
        assert dashboard["editable"] is False, path.name


# --------------------------------------- B-210 / A-201: the owner predicate


def _dashboard(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _raw_sql_targets(dashboard: dict) -> list[tuple[int, str]]:
    """`(panel id, rawSql)` for every SQL target in a dashboard."""
    return [
        (panel["id"], target["rawSql"])
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
        if "rawSql" in target
    ]


def _query_variables(dashboard: dict) -> list[tuple[str, str]]:
    return [
        (var["name"], var["query"])
        for var in dashboard["templating"]["list"]
        if var["type"] == "query"
    ]


# The predicate `fleet-api/app/queries.py` carries on every vehicle-touching
# statement, transliterated into Grafana's interpolation.
#
# Pinned as one **contiguous** string rather than as a set of fragments, and
# that is not pedantry — it is a correction this file earned. The first version
# of this test asserted the three parts separately, and a deliberate mutation
# that changed `vehicle_id IN (...)` to `1=1 IN (...)` — removing the entire
# constraint while leaving every fragment in place — passed it. Asserting the
# whole predicate, including the column it constrains, is what makes "this panel
# is scoped" the thing being tested rather than "this panel mentions scoping".
#
# Compared against whitespace-normalised SQL so that indentation inside the
# rawSql string is not part of the contract.
OWNER_PREDICATE = (
    "vehicle_id IN ( SELECT vehicle_id FROM vehicles "
    "WHERE ${whole_fleet:sqlstring}::boolean "
    "OR owner_id = nullif(${owner:sqlstring}, '')::uuid)"
)

# The same rule for the `vehicles` table itself, where the predicate is the
# outer WHERE rather than a subquery — the template variable's case.
OWNER_PREDICATE_DIRECT = (
    "FROM vehicles WHERE (${whole_fleet:sqlstring}::boolean "
    "OR owner_id = nullif(${owner:sqlstring}, '')::uuid)"
)


def _norm(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).strip()


def test_every_rawsql_panel_carries_an_owner_predicate():
    """**The test that would have caught B-210 and A-201 together.**

    Panels 1-4 and 13 had no owner predicate and no vehicle predicate at all —
    `count(*) FROM readings`, `count(DISTINCT vehicle_id) FROM readings`,
    `count(*) FROM alerts WHERE closed_at IS NULL`, `sum(distance_km) FROM
    trips`, and an open-alerts table selecting `vehicle_id, kind, severity,
    detail::text` for the whole fleet. `app.js` framed that dashboard on every
    vehicle detail page including for the `owner` role, so an owner saw every
    other owner's alert details and a picker enumerating the entire fleet, beside
    an API that answered 404 for those same cars.

    Written as an invariant over *every* SQL target rather than as five named
    panels, because a sixth panel is exactly how this comes back, and it would
    look perfectly ordinary in review. The `${vehicle:sqlstring}` filter on
    panels 10-12 is not a substitute: it is a display filter the viewer chooses,
    not an authorization boundary.
    """
    for path in (FLEET_OVERVIEW, PIPELINE_HEALTH):
        dashboard = _dashboard(path)
        targets = _raw_sql_targets(dashboard)
        if path is FLEET_OVERVIEW:
            assert len(targets) >= 7, (
                f"only {len(targets)} SQL targets found in {path.name} — the "
                "walk is broken, not the dashboard"
            )
        for panel_id, sql in targets:
            assert OWNER_PREDICATE in _norm(sql), (
                f"{path.name} panel {panel_id} does not carry the owner "
                f"predicate:\n{sql}"
            )


def test_the_vehicle_picker_is_scoped_too():
    """The `vehicle` template variable was `SELECT vehicle_id FROM vehicles` with
    no filter, so the picker itself enumerated every vehicle ID in the database —
    the exact existence disclosure §6.6's 404-not-403 rule exists to prevent, and
    a disclosure that survives every panel being scoped."""
    variables = _query_variables(_dashboard(FLEET_OVERVIEW))
    assert variables, "no query variables found — the walk is broken"
    for name, query in variables:
        assert OWNER_PREDICATE_DIRECT in _norm(query), (
            f"variable {name!r} is unscoped:\n{query}"
        )


def test_the_scoped_view_fails_closed_and_is_not_an_injection_point():
    """B-210's own caveat, made executable: a URL parameter is not an
    authorization boundary, so the least this can do is fail safe.

    Three properties. (1) An empty `owner` with `whole_fleet=false` yields **no
    rows**, not every row: `nullif('', '')` is NULL, `owner_id = NULL` is NULL,
    and NULL is not true. (2) Nothing is interpolated with `:raw`, which would
    splice attacker-controlled text straight into the statement — the whole
    reason the predicate is written with `:sqlstring` and casts. (3) The casts
    are what reject a malformed value loudly instead of widening the predicate.
    """
    for path in (FLEET_OVERVIEW, PIPELINE_HEALTH):
        text = path.read_text(encoding="utf-8")
        assert ":raw}" not in text, (
            f"{path.name} interpolates a variable with :raw, which is a SQL "
            "injection point regardless of what the predicate around it says"
        )

    for _panel_id, sql in _raw_sql_targets(_dashboard(FLEET_OVERVIEW)):
        assert "nullif(${owner:sqlstring}, '')::uuid" in sql
        assert "${whole_fleet:sqlstring}::boolean" in sql


def test_the_hidden_variables_are_declared_before_the_query_that_uses_them():
    """Grafana resolves template variables in list order, so a query variable
    that references a constant declared *after* it interpolates an empty string —
    which, for this predicate, silently means "no rows" and reads as a broken
    datasource rather than as an ordering bug."""
    names = [var["name"] for var in _dashboard(FLEET_OVERVIEW)["templating"]["list"]]
    assert names.index("whole_fleet") < names.index("vehicle")
    assert names.index("owner") < names.index("vehicle")

    # Hidden, because they are not a control the viewer operates.
    for var in _dashboard(FLEET_OVERVIEW)["templating"]["list"]:
        if var["name"] in ("owner", "whole_fleet"):
            assert var["hide"] == 2, var


# ------------------------------------------------------ B-215: the read cost


def test_no_panel_queries_the_raw_readings_hypertable():
    """B-215 / B-104, and the condition B2 named for the 10x read-path win.

    Eight panels queried raw `readings` on a 5 s refresh against the single
    unreplicated database that was simultaneously absorbing 500 inserts/s.
    Panel 1's 5-minute `count(*)` alone is 10N x 300 rows every 5 s — 600N
    rows/s, 300,000/s at 500 vehicles, from one browser tab. And because Grafana
    is anonymous, one forgotten tab sustained that indefinitely with nobody
    logged in.

    Migration 004 created `readings_1m` and `readings_1h` and nothing read
    either. This asserts that is no longer true. The word-boundary match is
    deliberate: `readings_1m` must pass and `readings` must not.
    """
    for path in (FLEET_OVERVIEW, PIPELINE_HEALTH):
        for panel_id, sql in _raw_sql_targets(_dashboard(path)):
            assert not re.search(r"\breadings\b(?!_)", sql), (
                f"{path.name} panel {panel_id} still reads the raw hypertable:\n{sql}"
            )
    for name, query in _query_variables(_dashboard(FLEET_OVERVIEW)):
        assert not re.search(r"\breadings\b(?!_)", query), (
            f"variable {name!r} still scans raw readings: {query}"
        )


def test_the_refresh_interval_is_not_five_seconds():
    """`refresh: "5s"` multiplied every query cost above by twelve a minute. The
    picker's own interval list is narrowed as well, so the value cannot be put
    back from the UI on a dashboard whose point is that it is a file."""
    for path in (FLEET_OVERVIEW, PIPELINE_HEALTH):
        dashboard = _dashboard(path)
        assert dashboard["refresh"] == "30s", (path.name, dashboard["refresh"])
        offered = dashboard["timepicker"]["refresh_intervals"]
        assert "5s" not in offered and "10s" not in offered, (path.name, offered)


# ------------------------------------------------- B-207 / B-217: the second half


def test_the_prometheus_datasource_exists_and_the_pipeline_dashboard_uses_it():
    """B-217. Only Fleet Overview existed, and the other three §9 dashboards were
    *unbuildable* rather than unwritten: lag, throughput, error rate, replica
    count and all four SLOs are Prometheus series, and there was one SQL
    datasource. Pipeline Health is the one that surfaces B-207's failures."""
    text = DS_PROMETHEUS.read_text(encoding="utf-8")
    assert re.search(r"^\s+type:\s*prometheus\s*$", text, re.M)
    assert re.search(r"^\s+uid:\s*fc-prometheus\s*$", text, re.M)
    assert "http://prometheus:9090" in text

    dashboard = _dashboard(PIPELINE_HEALTH)
    uids = {
        target["datasource"]["uid"]
        for panel in dashboard["panels"]
        for target in panel.get("targets", [])
        if "datasource" in target
    }
    assert "fc-prometheus" in uids, uids


def test_prometheus_is_not_published_through_the_ingress():
    """Prometheus has no authentication and its query API accepts arbitrary
    PromQL, so a `/prometheus` path on the published surface would recreate the
    shape of B-201 one tier over. Asserted on the Ingress rather than trusted to
    a comment, because "what is published to users" is supposed to be one `cat`
    of that file."""
    ingress = _doc("Ingress", "fleet")
    # kustomize re-emits the path list with `backend:` sorted first, so `path:`
    # arrives as an ordinary indented key rather than the sequence head it is in
    # the source file.
    paths = re.findall(r"^\s+path: (\S+)$", ingress, re.M)
    assert paths, "no ingress paths parsed — the render or the regex broke"
    assert "/prometheus" not in paths, paths
    backends = re.findall(r"^\s+name: (\S+)$", ingress, re.M)
    assert "prometheus" not in backends, backends
    # The three that are published, unchanged.
    assert set(paths) == {"/api", "/grafana", "/"}, paths
