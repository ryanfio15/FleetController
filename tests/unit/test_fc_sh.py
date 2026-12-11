"""`fc.sh`'s gates, asserted.

Everything in this project delegates to `fc.sh` — the Makefile, `k8s-up`,
`fleetctl.py`, the README's instructions — and none of it was covered by a
test. Two of its defects were the same shape: a command that reports success
whatever happens. `verify` printed the *string* "PASS if ..." and always exited
0, so a stalled pipeline, one 400 s behind and zero rows were all a pass; an
unrecognised subcommand fell off the end of the `case` and also exited 0, so
`./fc.sh verfiy` "succeeded".

Sourcing `fc.sh` defines its helpers and dispatches nothing, so the assertions
can be driven against synthetic psql output with no stack running. That is the
point: a gate that needs a live 50-car fleet to exercise is a gate that gets
exercised once.

`assert_env_keys` is the third member of the "reports success whatever happens"
family, and the most expensive one. Three Postgres role passwords
(FLEET_WRITER_PASSWORD, FLEET_API_PASSWORD, GRAFANA_RO_PASSWORD) could be
entirely absent from an env file while every single layer reported success:
`deploy/k8s/base/migrate-job.yaml` reads them with `optional: true`, so a
missing key is not an admission error for the Job; `db/migrate.sh`'s
`set_role_password` treated unset/empty as "skip", logged "no password supplied
for <role>, leaving it unset" and returned 0, so the Job reported `Completed`;
and `./fc.sh up` copied `.env.example` only when `.env` was ABSENT, never
reconciling an existing one. Meanwhile the three consumers reference the same
keys as REQUIRED secretKeyRefs, so four pods (fleet-api x2, grafana, processor)
sat in `CreateContainerConfigError` with "couldn't find key
FLEET_WRITER_PASSWORD in Secret fleet/fleet-db-<hash>" and JetStream lag climbed
to 459/500 because the processor never started. The one layer that could have
named the cause was the one that stayed quiet. The tests below hold the guard
that now refuses the apply first, and — because the guard's wording is quoted by
four documents — they pin its error text too.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FC_SH = ROOT / "fc.sh"

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not on PATH")


def run(snippet: str, **env) -> subprocess.CompletedProcess:
    """Source fc.sh, then run `snippet` against its helpers."""
    script = f'set -euo pipefail\nsource "{FC_SH.as_posix()}"\n{snippet}\n'
    return subprocess.run(
        [BASH, "-c", script],
        cwd=ROOT,
        capture_output=True,
        text=True,
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", **env},
    )


# ------------------------------------------------- the exit criterion (A-302)
# Rows are "readings|vehicles|seconds_behind", as `psql -tAq` prints them.


def test_a_healthy_stack_passes():
    done = run('assert_exit_criterion "1800|3|1.2" 3')
    assert done.returncode == 0, done.stderr
    assert "PASS" in done.stdout


def test_no_readings_fails_and_names_the_check():
    """The 99999 is fc.sh's coalesce for `max(ts)` over an empty window."""
    done = run('assert_exit_criterion "0|0|99999" 3')
    assert done.returncode == 1
    assert "FAIL: readings_last_minute = 0" in done.stderr
    assert "PASS" not in done.stdout


def test_a_lagging_pipeline_fails():
    """The latency floor §14 calls the most transferable lesson of Stage 0."""
    done = run('assert_exit_criterion "1800|3|400.0" 3')
    assert done.returncode == 1
    assert "FAIL: seconds_behind = 400.0" in done.stderr


def test_lag_is_compared_as_a_float_not_a_string():
    """4.9 < 5 and 11.0 > 5; a string compare gets the second one wrong."""
    assert run('assert_exit_criterion "10|3|4.9" 3').returncode == 0
    assert run('assert_exit_criterion "10|3|11.0" 3').returncode == 1


def test_a_shrunken_fleet_fails():
    """A leaked ordinal or a crashed sim used to pass this gate unnoticed."""
    done = run('assert_exit_criterion "1800|2|1.2" 3')
    assert done.returncode == 1
    assert "FAIL: vehicles = 2, expected 3" in done.stderr


def test_every_failing_check_is_named_not_just_the_first():
    done = run('assert_exit_criterion "0|1|99999" 3')
    assert done.returncode == 1
    assert "readings_last_minute" in done.stderr
    assert "seconds_behind" in done.stderr
    assert "vehicles" in done.stderr


def test_an_unusable_row_fails_rather_than_passing():
    """A dead stack gives empty output; that must not read as healthy."""
    for row in ("", "   ", "ERROR: relation readings does not exist"):
        done = run(f'assert_exit_criterion "{row}" 3')
        assert done.returncode == 1, row
        assert "FAIL" in done.stderr


def test_whitespace_and_carriage_returns_are_tolerated():
    """psql through `docker compose exec` on Windows brings CRs with it."""
    done = run('assert_exit_criterion " 1800|3|1.2 " 3')
    assert done.returncode == 0, done.stderr


# ------------------------------------ the expected fleet size (A-302 round 2)
# `dc` is stubbed, so these exercise the derivation without Docker.


def test_the_expected_fleet_size_is_the_running_one_not_sim_count():
    """The regression this fixes: `scale 50 && verify` false-FAILed.

    SIM_COUNT is the declared size and `./fc.sh scale N` does not write it
    back, so comparing against it reported "FAIL: vehicles = 50, expected 3" on
    a healthy 50-car fleet — on the project's own headline demo sequence.
    """
    stub = 'dc() { for i in $(seq 1 50); do echo "container$i"; done; }\n'
    done = run(stub + "running_sim_count", SIM_COUNT="3")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "50"

    # And the end-to-end shape of the regressed case: 50 running, 50 in the
    # database, a healthy lag -> PASS.
    done = run(
        stub + 'assert_exit_criterion "30000|50|1.1" "$(running_sim_count)"',
        SIM_COUNT="3",
    )
    assert done.returncode == 0, done.stderr + done.stdout
    assert "PASS" in done.stdout


def test_a_shrunken_fleet_still_fails_against_the_running_count():
    """Deriving the expectation must not make the check vacuous.

    It compares distinct vehicle_ids in the database against running sims, so a
    sim that is up but not delivering is still caught.
    """
    stub = 'dc() { echo c1; echo c2; echo c3; echo c4; echo c5; echo c6; }\n'
    done = run(
        stub + 'assert_exit_criterion "1800|3|1.2" "$(running_sim_count)"',
        SIM_COUNT="3",
    )
    assert done.returncode == 1
    assert "FAIL: vehicles = 3, expected 6" in done.stderr


def test_the_declared_size_is_the_fallback_when_nothing_runs():
    stub = "dc() { return 0; }\n"  # no output: nothing running
    assert run(stub + "running_sim_count", SIM_COUNT="7").stdout.strip() == "7"
    assert run(stub + "running_sim_count").stdout.strip() == "3"


def test_a_failing_compose_call_does_not_abort_the_check():
    """`set -euo pipefail` is on; `dc ps` failing must not kill verify."""
    stub = 'dc() { echo "boom" >&2; return 1; }\n'
    done = run(stub + "running_sim_count", SIM_COUNT="4")
    assert done.returncode == 0, done.stderr
    assert done.stdout.strip() == "4"


# ------------------------------------------- the fleet-size guards (A-304/312)


@pytest.mark.parametrize("bad", ["abc", "0", "-1", "3.5", "", "2x", "1e3"])
def test_a_non_numeric_count_is_refused(bad):
    done = run(f'require_positive_int "{bad}" "vehicle count"')
    assert done.returncode == 2
    assert "positive integer" in done.stderr


@pytest.mark.parametrize("good", ["1", "3", "50"])
def test_a_plausible_count_is_accepted(good):
    assert run(f'require_fleet_size "{good}"').returncode == 0


def test_sim_max_vehicles_cannot_lift_the_cap_past_the_seed():
    """The sim's own advice used to be "raise SIM_MAX_VEHICLES".

    Following it produces sim-car-50+, which ingest accepts with 202 and the
    processor then discards on a foreign-key violation. Silent total data loss
    with a success code — so an env var must not be able to authorise it, and
    the message has to point at the seed migration.
    """
    done = run("require_fleet_size 55", SIM_MAX_VEHICLES="60")
    assert done.returncode == 2
    assert "003_vehicle_ids_ordinal.sql" in done.stderr
    assert "foreign key" in done.stderr


def test_sim_max_vehicles_can_still_lower_the_cap():
    assert run("require_fleet_size 5", SIM_MAX_VEHICLES="4").returncode == 2
    assert run("require_fleet_size 4", SIM_MAX_VEHICLES="4").returncode == 0


def test_the_cap_is_read_from_the_seed_migration():
    """Not a fourth hardcoded copy of 50."""
    seed = (ROOT / "db/migrations/003_vehicle_ids_ordinal.sql").read_text(
        encoding="utf-8"
    )
    assert "generate_series(0, 49)" in seed, "update this test with the seed"

    assert run("require_fleet_size 50").returncode == 0
    assert run("require_fleet_size 51").returncode == 2
    assert run("echo $(seed_fleet_size)").stdout.strip() == "50"


# ------------------------------- the env-file preflight (role passwords)
# `assert_env_keys <file> <key>...` returns 0/1 and never exits, so these drive
# it by sourcing fc.sh exactly as the other helper tests do. Every fixture is
# written under pytest's `tmp_path`: pointing a test at the repository's real
# `.env` or at `deploy/k8s/overlays/kind/secret.env` would make the suite depend
# on an operator's gitignored, machine-specific secrets — and those are the two
# files the guard exists to police, so a test that read them could not fail on
# the machine where they are wrong.
#
# `run()` executes the snippet under `set -euo pipefail`, so a bare
# `assert_env_keys ...` as the LAST command makes the process exit code the
# function's return code. That is the same mechanism
# `test_no_readings_fails_and_names_the_check` relies on.

# The guard's summary line. Pinned as a module constant so every assertion below
# fails together if the wording moves — see test_the_error_phrase_is_pinned.
MISSING_KEYS_PHRASE = "missing or empty required key(s):"


def write_env(tmp_path: Path, body: str) -> str:
    """Write a synthetic env file and return the POSIX path to pass to bash.

    `run()` restricts PATH to /usr/bin:/bin, so the `grep` that does the
    matching is Git Bash's. It reads a `C:/...`-style absolute path fine; a
    backslash path would be eaten as escapes, hence `.as_posix()`.
    """
    target = tmp_path / "secret.env"
    target.write_text(body, encoding="utf-8")
    return target.as_posix()


def test_a_complete_env_file_passes(tmp_path):
    """The happy path returns 0, so a correct file never blocks an apply."""
    path = write_env(
        tmp_path,
        "POSTGRES_USER=fleet\nPOSTGRES_PASSWORD=pw\n"
        "FLEET_WRITER_PASSWORD=w\nGRAFANA_RO_PASSWORD=g\n",
    )
    done = run(
        f'assert_env_keys "{path}" POSTGRES_USER POSTGRES_PASSWORD'
        " FLEET_WRITER_PASSWORD GRAFANA_RO_PASSWORD"
    )
    assert done.returncode == 0, done.stderr


def test_success_is_silent(tmp_path):
    """A guard that prints on the happy path trains people to stop reading it.

    That is how the original problem stayed invisible: `k8s-apply` is already
    chatty, and one more cheerful line in it is one nobody reads. The guard must
    only speak when it is refusing.
    """
    path = write_env(tmp_path, "POSTGRES_USER=fleet\n")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER')
    assert done.returncode == 0, done.stderr
    assert done.stderr == "", done.stderr
    assert MISSING_KEYS_PHRASE not in done.stdout


def test_a_missing_key_is_named(tmp_path):
    """Returning 1 is not enough; the operator needs the key's name.

    The whole defect was a layer that knew the password was absent and did not
    say which role it belonged to.
    """
    path = write_env(tmp_path, "POSTGRES_USER=fleet\n")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER FLEET_WRITER_PASSWORD')
    assert done.returncode == 1
    assert "FLEET_WRITER_PASSWORD" in done.stderr
    assert MISSING_KEYS_PHRASE in done.stderr


def test_every_missing_key_is_named_not_just_the_first(tmp_path):
    """Names all failures in one run — the house rule for guards in fc.sh.

    `test_every_failing_check_is_named_not_just_the_first` holds the same
    property for `assert_exit_criterion`. It matters more here: an operator who
    fixes one key, re-runs, and is told about the next one learns that the guard
    is unreliable rather than that the file is short of three keys.
    """
    path = write_env(tmp_path, "POSTGRES_USER=fleet\n")
    done = run(
        f'assert_env_keys "{path}" POSTGRES_USER FLEET_WRITER_PASSWORD'
        " FLEET_API_PASSWORD GRAFANA_RO_PASSWORD"
    )
    assert done.returncode == 1
    assert "FLEET_WRITER_PASSWORD" in done.stderr
    assert "FLEET_API_PASSWORD" in done.stderr
    assert "GRAFANA_RO_PASSWORD" in done.stderr
    # One summary line carrying all three, in the order the caller passed them.
    assert (
        f"{MISSING_KEYS_PHRASE} FLEET_WRITER_PASSWORD FLEET_API_PASSWORD"
        " GRAFANA_RO_PASSWORD" in done.stderr
    )


def test_an_empty_value_counts_as_missing(tmp_path):
    """`KEY=` must fail, because empty and unset are indistinguishable later.

    `db/migrate.sh`'s `set_role_password` branches on `[ -z "$pw" ]`, which
    cannot tell `KEY=` from an unset KEY — both take the same path. That path
    used to log "no password supplied" and return 0; it now fails the migration
    when the role exists. Either way `KEY=` and unset must be the same answer
    here, or the two layers disagree about what a supplied password is: a guard
    that accepted `KEY=` would wave through a file that migrate.sh then fails
    on, which is the worst of both designs.
    """
    path = write_env(tmp_path, "POSTGRES_USER=fleet\nFLEET_WRITER_PASSWORD=\n")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER FLEET_WRITER_PASSWORD')
    assert done.returncode == 1
    assert "FLEET_WRITER_PASSWORD" in done.stderr


@pytest.mark.parametrize(
    "line",
    [
        "#FLEET_WRITER_PASSWORD=w",
        "# FLEET_WRITER_PASSWORD=w",
        "   # FLEET_WRITER_PASSWORD=w",
    ],
)
def test_a_commented_out_key_does_not_count_as_present(tmp_path, line):
    """A commented key is absent, however it is spaced.

    This is the real operator case rather than a theoretical one: a key gets
    commented out while debugging something else, the comment is never undone,
    and the stack then runs with no password for that role while nothing
    anywhere says so. A substring match for the key name would have passed all
    three of these, which is why the guard anchors on `^[[:space:]]*KEY=`.
    """
    path = write_env(tmp_path, f"POSTGRES_USER=fleet\n{line}\n")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER FLEET_WRITER_PASSWORD')
    assert done.returncode == 1
    assert "FLEET_WRITER_PASSWORD" in done.stderr


def test_a_value_with_leading_whitespace_is_still_present(tmp_path):
    """Indented assignments are legal in these files and must not false-fail.

    A guard that false-fails on a correct file is a guard that gets commented
    out, which would be strictly worse than the silent skip it replaced.
    """
    path = write_env(tmp_path, "  POSTGRES_USER=fleet\n\tFLEET_WRITER_PASSWORD=w\n")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER FLEET_WRITER_PASSWORD')
    assert done.returncode == 0, done.stderr


def test_a_missing_file_fails_and_lists_every_key(tmp_path):
    """Both lines are printed on purpose: one phrase covers both failures.

    An absent file and a short file are the same problem to the operator, so the
    missing-file case prints `no such file` AND the same
    `missing or empty required key(s):` summary. That way a single searchable
    phrase finds the explanation whichever shape the failure took — and the
    operator is told which keys the file needs, which a bare "no such file"
    does not say.
    """
    path = (tmp_path / "nope.env").as_posix()
    done = run(
        f'assert_env_keys "{path}" FLEET_WRITER_PASSWORD GRAFANA_RO_PASSWORD'
    )
    assert done.returncode == 1
    assert "no such file" in done.stderr
    assert MISSING_KEYS_PHRASE in done.stderr
    assert "FLEET_WRITER_PASSWORD" in done.stderr
    assert "GRAFANA_RO_PASSWORD" in done.stderr


def test_the_failure_points_at_the_example_file(tmp_path):
    """The remediation pointer is `<file>.example`, an invariant of the helper.

    True for both call sites (`.env` -> `.env.example`,
    `deploy/k8s/overlays/kind/secret.env` -> `.../secret.env.example`). A third
    call site whose example is named differently would print a path that does
    not exist, so the convention is held by a test.
    """
    path = write_env(tmp_path, "")
    done = run(f'assert_env_keys "{path}" POSTGRES_USER')
    assert done.returncode == 1
    assert f"{path}.example" in done.stderr


def test_the_error_phrase_is_pinned(tmp_path):
    """`missing or empty required key(s):` is quoted by four documents.

    `db/README.md`, `deploy/README.md`, `deploy/k8s/overlays/kind/README.md` and
    `deploy/k8s/overlays/kind/secret.env.example` all quote this phrase verbatim
    so that an operator who pastes the error into a search finds the
    explanation. Renaming it silently breaks all four — the docs would still
    read plausibly while matching nothing — so a test holds the literal string.
    """
    path = write_env(tmp_path, "")
    done = run(f'assert_env_keys "{path}" FLEET_WRITER_PASSWORD')
    assert MISSING_KEYS_PHRASE in done.stderr
    # And the consequence of bypassing it is spelled out, not left implied.
    assert "CreateContainerConfigError" in done.stderr


# ------------------------- the two call sites' key lists (the asymmetry)


def required_keys_at(target: str) -> list[str]:
    """Read back the key list of the `assert_env_keys` call for `target`.

    Parses `fc.sh` as text rather than executing the arm, because executing
    `k8s-apply` would reach `k delete job migrate` and mutate a real cluster.
    """
    source = FC_SH.read_text(encoding="utf-8")
    needle = f'assert_env_keys "{target}"'
    assert needle in source, f"no assert_env_keys call for {target}"
    tail = source[source.index(needle) + len(needle) :]

    # Collect the backslash-continued lines that make up the one command.
    command = ""
    for line in tail.splitlines():
        line = line.rstrip()
        continued = line.endswith("\\")
        command += line.rstrip("\\") + " "
        if not continued:
            break
    # Match variable-shaped tokens rather than splitting on whitespace: the
    # command ends in `; then`, and `GRAFANA_RO_PASSWORD;` would otherwise be
    # dropped as not variable-shaped — which silently turned this test into one
    # that ignored the last key in each list.
    return re.findall(r"\b[A-Z][A-Z0-9_]*\b", command)


def test_the_compose_guard_omits_fleet_api_password_on_purpose():
    """The two call sites' key lists differ by exactly one key, deliberately.

    Compose's fleet-api connects as the SUPERUSER
    (`deploy/compose/docker-compose.yml:226` builds FLEET_DB_DSN from
    POSTGRES_USER/POSTGRES_PASSWORD), while the cluster's connects as
    `fleet_api` (`deploy/k8s/base/fleet-api.yaml:128`). So requiring
    FLEET_API_PASSWORD in the `up` arm would fail the guard on a key nothing in
    Compose reads — blocking `./fc.sh up` on a perfectly correct `.env`, which
    is how a guard earns its way back out of the script. A future agent
    "tidying" the two lists into one would either do that or re-open the
    cluster hole, so the asymmetry is asserted rather than merely commented.
    """
    compose = required_keys_at("$ROOT/.env")
    assert "FLEET_WRITER_PASSWORD" in compose
    assert "GRAFANA_RO_PASSWORD" in compose
    assert "FLEET_API_PASSWORD" not in compose, (
        "Compose's fleet-api connects as the superuser; see "
        "deploy/compose/docker-compose.yml:226"
    )


def test_the_cluster_guard_requires_all_three_role_passwords():
    """All three are REQUIRED secretKeyRefs on the cluster, so all three gate.

    `deploy/k8s/base/processor.yaml`, `deploy/k8s/base/fleet-api.yaml` and
    `deploy/k8s/base/grafana.yaml` each reference one of these keys with no
    `optional:`, so a key missing from `secret.env` is a pod that never starts.
    Dropping any of the three from this list restores the original defect for
    that one role.
    """
    cluster = required_keys_at(
        "$ROOT/deploy/k8s/overlays/$K8S_OVERLAY/secret.env"
    )
    for key in (
        "POSTGRES_USER",
        "POSTGRES_PASSWORD",
        "POSTGRES_DB",
        "FLEET_WRITER_PASSWORD",
        "FLEET_API_PASSWORD",
        "GRAFANA_RO_PASSWORD",
    ):
        assert key in cluster, key


# ------------------------------------------------------ the dispatch (A-322)


def test_an_unknown_subcommand_exits_non_zero():
    done = subprocess.run(
        [BASH, FC_SH.as_posix(), "verfiy"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 2
    assert "unknown command: verfiy" in done.stderr


def test_help_exits_zero_and_prints_the_header():
    done = subprocess.run(
        [BASH, FC_SH.as_posix(), "help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
    )
    assert done.returncode == 0
    assert "Primary entrypoint" in done.stdout
    assert "./fc.sh verify" in done.stdout


def test_every_documented_subcommand_has_a_case_arm():
    """The help text is generated from the header block, so the two can drift.

    A documented command with no arm now exits 2 instead of silently printing
    help, which is a better failure but still a wrong one.
    """
    source = FC_SH.read_text(encoding="utf-8")
    header, body = source.split("set -euo pipefail", 1)

    documented = set()
    for line in header.splitlines():
        line = line.strip().lstrip("#").strip()
        if line.startswith("./fc.sh "):
            documented.add(line.split()[1])

    assert "verify" in documented and "k8s-apply" in documented  # self-check
    for name in sorted(documented):
        assert f"\n  {name})" in body or f"|{name})" in body, name
