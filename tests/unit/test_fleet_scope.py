"""The authorisation rule: who the caller is, and how much they may see.

The user-path counterpart to test_identity.py. These cover the decision that
determines whether an owner can read another owner's car — the one the plan
flags as easy to get subtly wrong (§6.6) — plus the SQL-level guarantee that
no endpoint can bypass it by forgetting a parameter.
"""

import re

import pytest
from conftest import import_service

# Neither module imports fastapi or psycopg, which is what lets CI run these
# with nothing installed but fc_common and pytest — the same discipline
# ingest-api's identity.py follows.
identity = import_service("fleet-api", "app.identity")
queries = import_service("fleet-api", "app.queries")

from_headers = identity.from_headers

OWNER_A = "11111111-1111-1111-1111-111111111111"
OWNER_B = "22222222-2222-2222-2222-222222222222"

DEFAULTS = {
    "allow_dev_identity": True,
    "default_user": OWNER_A,
    "default_role": "admin",
}


def test_absent_headers_fall_back_to_the_configured_default():
    # The UI must work with no login step; the default is what makes "open the
    # page and see the fleet" true.
    who = from_headers(None, None, **DEFAULTS)
    assert who.user_id == OWNER_A
    assert who.role == "admin"
    assert who.verified is False  # nothing here is cryptographically verified


def test_headers_win_over_the_defaults():
    who = from_headers(OWNER_B, "owner", **DEFAULTS)
    assert who.user_id == OWNER_B
    assert who.role == "owner"


def test_role_is_case_insensitive_and_trimmed():
    assert from_headers(OWNER_B, "  Owner ", **DEFAULTS).role == "owner"


def test_an_empty_header_means_absent_not_invalid():
    # A proxy that strips a header often leaves an empty one behind, and an
    # empty role is a missing role rather than a bad one. Falling back is the
    # same path as sending nothing at all; it is never a widening of scope,
    # because the default is configuration rather than caller input.
    assert from_headers("", "", **DEFAULTS).role == "admin"


@pytest.mark.parametrize("role", ["superuser", "Admin ro", "own-er", "root"])
def test_unknown_roles_are_rejected_not_defaulted(role):
    # Defaulting a typo'd role to `owner` would lock out a real operator;
    # defaulting it to `admin` would be the opposite and far worse.
    assert from_headers(OWNER_A, role, **DEFAULTS) is None


@pytest.mark.parametrize(
    "user",
    ["not-a-uuid", "1111", OWNER_A[:-1], OWNER_A + "1", "zzzzzzzz-1111-1111-1111-111111111111"],
)
def test_malformed_user_ids_are_rejected_at_the_edge(user):
    # owner_id is a UUID column. Letting a non-UUID through turns a bad request
    # into a Postgres cast error, which surfaces as a 500.
    assert from_headers(user, "owner", **DEFAULTS) is None


def test_disabling_dev_identity_rejects_everything():
    # What this service should look like the day Keycloak lands and someone
    # leaves the header path wired up.
    assert from_headers(OWNER_A, "admin", **{**DEFAULTS, "allow_dev_identity": False}) is None


# --------------------------------------------------------------------- scope


def test_only_owner_is_scoped():
    assert from_headers(OWNER_A, "owner", **DEFAULTS).sees_whole_fleet is False
    assert from_headers(OWNER_A, "admin", **DEFAULTS).sees_whole_fleet is True
    assert from_headers(OWNER_A, "operator", **DEFAULTS).sees_whole_fleet is True


# Hoisted out of the parametrize so test_statement_list_is_exhaustive below can
# compare it against queries.py itself. Hand-maintained lists rot silently; this
# one now cannot.
VEHICLE_STATEMENTS = ["FLEET", "SERIES", "TRIPS", "ALERTS", "ACK", "ACK_LOOKUP", "SUMMARY"]


@pytest.mark.parametrize("name", VEHICLE_STATEMENTS)
def test_every_vehicle_touching_statement_carries_the_scope_predicate(name):
    """The structural half of the rule.

    Each statement that can reach a vehicle must filter on it in SQL, so a new
    endpoint cannot over-share by forgetting a check in Python. A statement
    added without the predicate fails here rather than in production.
    """
    sql = getattr(queries, name)
    assert "%(whole_fleet)s" in sql
    assert "owner_id = %(user_id)s::uuid" in sql


def test_statement_list_is_exhaustive():
    """The list above must name every statement, not just the ones we remembered.

    Without this, a new statement can be added to queries.py and never checked
    for the scope predicate — the parametrize list is hand-written, so the
    structural guarantee above is only as good as somebody's memory. Compared
    against the module rather than a second hand-written list, so there is one
    place to update and it is the one that matters.

    READYZ is the only exemption: `SELECT 1` touches no vehicle data, so there
    is nothing for the predicate to scope. Anything else new is in scope by
    default, which is the direction this should fail in.
    """
    declared = {
        name
        for name in dir(queries)
        # Uppercase, public, and a string: that is what a SQL constant looks
        # like here. MIN_WINDOW_HOURS is uppercase too but is a float, and
        # series_window is a function — neither is a statement.
        if name.isupper() and not name.startswith("_") and isinstance(getattr(queries, name), str)
    }
    assert declared - {"READYZ"} == set(VEHICLE_STATEMENTS)


# ------------------------------------------------------------ reading windows


def _strip_sql_comments(sql: str) -> str:
    """SQL with `--` comments removed.

    Every assertion below looks for a predicate by its text, so a comment that
    merely *discusses* one would otherwise satisfy the check — and these
    statements are heavily commented precisely because the predicates are the
    security- and cost-relevant part.
    """
    return "\n".join(line.split("--")[0] for line in sql.splitlines())


def _readings_scans(sql: str) -> list[tuple[str, str]]:
    """One (before, after) pair per read of the `readings` hypertable.

    Split rather than counted, so each scan is checked against *its own*
    predicate instead of against the statement's supply of predicates in
    aggregate. `before` is needed because what makes a per-vehicle lookup safe
    is the construct it sits in (a correlated LATERAL, evaluated once per outer
    row), which appears *above* the FROM.

    Known limit: a scan's `after` segment runs to the start of the next scan, so
    a bound sitting textually between two scans is credited to the earlier one.
    That is the safe direction for the shape of these statements — the predicate
    always follows its FROM inside the same clause — and far tighter than
    counting occurrences.
    """
    body = _strip_sql_comments(sql)
    parts = body.split("FROM readings")
    return [
        ("FROM readings".join(parts[: i + 1]), parts[i + 1])
        for i in range(len(parts) - 1)
    ]


READING_STATEMENTS = [name for name in VEHICLE_STATEMENTS if "FROM readings" in getattr(queries, name)]

# A scan is safe if it is bounded in *time* — it cannot read more history than
# the window — or if it is a *per-vehicle index probe*, which cannot read more
# vehicles than the caller may already see.
_TIME_BOUND = re.compile(r"\.ts\s*>\s*now\(\)\s*-")

# The per-vehicle branch is deliberately narrow, because the obvious loose
# version is wrong in a way that matters. `JOIN scoped s ON r.vehicle_id =
# s.vehicle_id` is also an equality on vehicle_id, but it is a *cross-fleet*
# join: it reads all of history for every scoped vehicle, which is precisely the
# scan this rule exists to forbid. Two things therefore have to hold, and a join
# has neither:
#   - the equality is the subquery's own WHERE, not a join's ON; and
#   - the scan sits inside a correlated LATERAL, so it is evaluated once per
#     outer row and readings_vehicle_ts makes each evaluation one index probe.
_VEHICLE_PROBE = re.compile(r"WHERE\s+\w+\.vehicle_id\s*=\s*s\.vehicle_id")
_SINGLE_VEHICLE = re.compile(r"WHERE\s+\w+\.vehicle_id\s*=\s*%\(vehicle_id\)s")
_LATERAL = re.compile(r"LATERAL\s*\(\s*(?:[^()]|\([^()]*\))*$", re.S)


def _is_bounded(before: str, after: str) -> bool:
    if _TIME_BOUND.search(after):
        return True
    # A lateral correlated to one scoped vehicle: one index probe per vehicle.
    if _LATERAL.search(before) and _VEHICLE_PROBE.search(after):
        return True
    # Pinned to a single caller-named vehicle, which is the same index probe
    # reached a different way.
    return bool(_SINGLE_VEHICLE.search(after))


@pytest.mark.parametrize("name", READING_STATEMENTS)
def test_every_readings_scan_is_bounded(name):
    """No read of `readings` may be unbounded in both time and vehicle.

    readings is a hypertable with a year of chunks ahead of it, so a scan
    bounded by neither is the one query here capable of hurting a shared
    database. Checked per scan, not per statement: SUMMARY reads the table
    twice and FLEET now reads it twice, so a new unbounded scan would otherwise
    hide behind an existing scan's bound.

    Two accepted forms, because `last_seen` taught us the hard way that
    insisting on the time form produces wrong answers. `FLEET`'s lateral
    `max(ts)` has no time predicate at all and must not acquire one — it is
    bounded by the scoped vehicle set instead, which is both exact and cheaper
    than the window it replaced. Asserting "every scan is time-bounded" would
    fail that correct query and pass a scan bounded to one vehicle across all
    of history, so it is the wrong rule in both directions.
    """
    sql = getattr(queries, name)
    scans = _readings_scans(sql)
    assert scans, f"{name} was listed as reading `readings` but does not"
    for i, (before, after) in enumerate(scans):
        assert _is_bounded(before, after), (
            f"{name} scan #{i + 1} of `readings` is bounded by neither time nor "
            f"a per-vehicle index probe — it grows with fleet size and history"
        )


def test_fleet_reads_readings_exactly_twice_and_for_different_reasons():
    """Pins the shape the A-205 fix settled on, because it is not obvious.

    One bounded scan builds `metrics` (a *current* readout, meaningless outside
    stale_after_seconds) and one unbounded-in-time lateral builds `last_seen`
    (a fact about the past, wrong if windowed). Collapsing them back into a
    single windowed CTE is exactly the regression this fixes, and it would look
    like a simplification to someone who had not read the comment.
    """
    scans = _readings_scans(queries.FLEET)
    assert len(scans) == 2, f"expected 2 readings scans in FLEET, found {len(scans)}"
    (_, metrics_after), (last_seen_before, last_seen_after) = scans
    assert _TIME_BOUND.search(metrics_after), "the metrics CTE lost its time bound"
    assert not _TIME_BOUND.search(last_seen_after), (
        "the last_seen lateral acquired a time bound; that is the defect, not the fix — "
        "a vehicle stale by more than the window would report last_seen: null"
    )
    assert _LATERAL.search(last_seen_before), "last_seen is no longer a correlated lateral"
    assert _VEHICLE_PROBE.search(last_seen_after), "the last_seen lateral lost its correlation"


def test_last_seen_is_exact_and_not_derived_from_the_windowed_cte():
    """`last_seen` must be the lateral's max(ts), never `max(l.ts)`.

    This is the assertion that would have caught the regression A3 measured: a
    vehicle whose newest reading was 5 minutes old returned 0 rows from the
    windowed CTE, so `max(l.ts)` was NULL, the API emitted `last_seen: null`,
    and the UI rendered **"never"** for a car seen five minutes ago. The status
    chip said `offline` either way, which is why nothing else noticed.
    """
    sql = _strip_sql_comments(queries.FLEET)
    assert "ls.last_seen" in sql, "last_seen is no longer sourced from the lateral"
    assert "max(r2.ts) AS last_seen" in sql, "the lateral no longer computes max(ts)"
    assert "max(l.ts)" not in sql, (
        "last_seen is back to max() over the windowed CTE, which renders a stale "
        "vehicle as never-seen"
    )
    # The lateral must not be able to drop a scoped vehicle, or a car with no
    # readings at all would vanish from the grid instead of showing as offline.
    assert "LEFT JOIN LATERAL" in sql
    assert ") ls ON true" in sql


def test_the_fleet_window_is_the_configured_staleness_not_a_literal():
    """FLEET's window must be the parameter, and must stay the parameter.

    It was `INTERVAL '15 minutes'`, which is ~20x wider than anything that reads
    the result can use: main.py's _status() calls a vehicle offline past
    stale_after_seconds, and the only other consumer is the rendered metrics
    object, so a reading older than that cannot change the output. FLEET is also
    the default view, so it runs on every page load for every user.

    Pinning it to `%(stale_s)s` — the same parameter SUMMARY's `online` subquery
    uses — is what keeps the two from drifting apart, and keeps a future "just
    widen it a bit" from being a one-character change nobody reviews.
    """
    assert "r.ts > now() - make_interval(secs => %(stale_s)s)" in queries.FLEET
    assert "r.ts > now() - make_interval(secs => %(stale_s)s)" in queries.SUMMARY
    # No hardcoded interval *literal* anywhere in FLEET. Matched as the word
    # followed by a quote, so `make_interval(...)` — which contains the
    # substring — does not look like the thing being prohibited.
    assert not re.search(r"\bINTERVAL\s*'", queries.FLEET, re.I)


def test_series_intervals_are_built_from_numbers_not_formatted_strings():
    """SERIES must not route a caller's number through a string into a SQL type.

    `f"{hours * 3600} seconds"` cast to ::interval looks safe — the value is
    parameterised and server-bound — but Python switches to exponent notation
    below 1e-4, so `?hours=1e-8` produced the text "3.6e-05 seconds", which
    Postgres's interval parser rejects: an uncaught DataError, i.e. a 500, from
    a plain GET. `make_interval(secs => …)` takes the number itself, so the
    `gt=0` validation and the clamp apply to the same value Postgres evaluates.
    """
    assert "make_interval(secs => %(window_s)s)" in queries.SERIES
    assert "make_interval(secs => %(bucket_s)s)" in queries.SERIES
    # No string-to-interval cast left anywhere in this statement.
    assert "::interval" not in queries.SERIES


@pytest.mark.parametrize("name", VEHICLE_STATEMENTS)
def test_no_statement_builds_an_interval_out_of_text(name):
    """queries.py's third convention, enforced module-wide rather than per-fix.

    The exponent-notation 500 was only reachable through SERIES, because that is
    the statement whose interval came from caller input. The convention is
    uniform anyway: a `::interval` cast of a bound string is the shape of the
    defect, and leaving one standing — even a safe one over server-side config,
    which `stale_s` was — is leaving the precedent that the next interval gets
    copied from.
    """
    assert "::interval" not in getattr(queries, name)
