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
"""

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
