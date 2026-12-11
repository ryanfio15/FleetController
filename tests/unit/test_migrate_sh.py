"""`db/migrate.sh`'s role-password handling, proved without a database.

The defect this file exists to prevent is the most expensive kind in this
repository: every layer reported success while the stack was broken.

Three Postgres role passwords (`FLEET_WRITER_PASSWORD`, `FLEET_API_PASSWORD`,
`GRAFANA_RO_PASSWORD`) could be entirely absent from an operator's env file and
nothing said so. `set_role_password` treated unset or empty as "skip", logged
"migrate: no password supplied for <role>, leaving it unset", and returned 0, so
the script exited 0 and the Kubernetes migration Job reported `Completed`.
Meanwhile the three consumers read the same Secret keys as **required**
`secretKeyRef`s, so they never started at all: observed on a kind cluster as
four pods (fleet-api x2, grafana, processor) in `CreateContainerConfigError`
with

    Error: couldn't find key FLEET_WRITER_PASSWORD in Secret
    fleet/fleet-db-gchbhcb4ch

while the migrate Job said `Completed` and JetStream lag climbed to 459/500
because the processor was down. The one layer that knew the password was missing
was the one that stayed quiet.

THE INVARIANT THESE TESTS HOLD: `set_role_password` skips silently for a role
that does NOT exist, and FAILS for a role that exists with no password supplied.
Before the change those two cases were indistinguishable — the function never
asked the database whether the role was there — and conflating them is precisely
what let three absent passwords read as a successful migration.

WHY A STUB `psql` AND NOT A DATABASE. A test that needs a live TimescaleDB is a
test that skips, and a skipped test is not a passing one. `tests/unit/
test_rollup_sql.py` is exactly that and is one of this suite's three skips — it
proves nothing on a developer machine or in continuous integration (CI) unless
someone remembers to stand a database up. The behaviour under test here is pure
shell control flow: which branch is taken, what is logged, and what the exit
code is. None of that needs a server, so none of it should be allowed to skip.

The design is safe by construction, following `tests/unit/test_make_ca.py`: the
script is copied into `tmp_path` and the copy is what runs, so nothing here can
reach a real database, a real migration directory, or the operator's env files
even if the script under test is completely broken.

The script is invoked with `sh`, never `bash`. `db/migrate.sh` begins
`#!/usr/bin/env sh`, runs as `sh /migrate.sh` under Compose
(`deploy/compose/docker-compose.yml:82`) and as `sh /migrations/migrate.sh` in
the Kubernetes Job. Running it under `bash` here would let a bashism —
`[[ ]]`, `+=`, `local`, an array — pass the suite and then fail inside the
container, which is the single most likely bug to be introduced into this file
later.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MIGRATE_SH = ROOT / "db" / "migrate.sh"

# POSIX `sh`, deliberately, not `bash` — see the module docstring. Resolved the
# same way tests/unit/test_fc_sh.py:26-27 resolves bash, so the module skips
# rather than errors on a machine without it.
SH = shutil.which("sh")
pytestmark = pytest.mark.skipif(SH is None, reason="sh is not on PATH")


# --------------------------------------------------------------- the stubs --
# THE MECHANISM THAT MAKES THIS HARNESS POSSIBLE: db/migrate.sh:12 defines a
# shell function named `psql` that calls `command psql`. `command` deliberately
# bypasses function lookup and does a PATH search, which is what stops that
# wrapper recursing into itself — and it is also what lets us put an executable
# named `psql` earlier on PATH and have the real script call it instead of a
# server. No edit to the script, no injection point, no database.
#
# THE STUB'S CONTRACT, stated so the next agent knows its limits. It models
# exactly two things:
#   1. WHICH ROLES EXIST — driven by $STUB_EXISTING_ROLES, a space-separated
#      list. The existence probe prints `1` for a role in that list and nothing
#      for a role that is not. That one switch is what every test below turns.
#   2. WHETHER AN `ALTER ROLE` WAS ISSUED — appended to $STUB_LOG, so a test can
#      assert that a password really was set rather than only that the script
#      exited 0. "Exited 0" is the assertion that failed us the first time.
#
# It models NOTHING ELSE. It does not implement psql's SQL semantics, its
# quoting or interpolation rules (`:'pw'`, `:"role"` are not evaluated), its
# error codes, ON_ERROR_STOP, transactions, or `--single-transaction`. Every
# other invocation exits 0 silently. A future test that needs more than "which
# role exists" and "did an ALTER happen" must grow this stub deliberately and
# document what it added — quietly widening it would turn these tests into ones
# that look stronger than they are.
PSQL_STUB = r"""#!/usr/bin/env sh
# A fake psql. See the contract in tests/unit/test_migrate_sh.py.
input=$(cat)

# db/migrate.sh passes the role as two argv words: `-v` then `role=<name>`.
role=""
for arg in "$@"; do
    case "$arg" in
        role=*) role=${arg#role=} ;;
    esac
done

case "$input" in
    *pg_roles*)
        # The existence probe. Print 1 only for a role the test declared to
        # exist; printing nothing is what the real server does for a role that
        # is absent, and `exists=$(...)` then holds the empty string.
        for existing in ${STUB_EXISTING_ROLES:-}; do
            if [ "$existing" = "$role" ]; then
                echo 1
                exit 0
            fi
        done
        exit 0
        ;;
    *"ALTER ROLE"*)
        # Recorded rather than counted, so a test can assert WHICH roles had a
        # password set and not merely how many.
        echo "ALTER $role" >> "$STUB_LOG"
        exit 0
        ;;
esac

# Everything else: the schema_migrations CREATE TABLE, the per-file applied
# probe, the migration apply itself. Silent success.
exit 0
"""

# The readiness loop at db/migrate.sh:15-21 polls for up to 60 seconds and then
# exits 1 with "database never became ready". Exiting 0 on the first call makes
# it break out immediately, so these tests cost no wall-clock time.
PG_ISREADY_STUB = """#!/usr/bin/env sh
exit 0
"""


@pytest.fixture
def harness(tmp_path):
    """A byte-identical copy of db/migrate.sh plus stubs ahead of it on PATH.

    The copy is what runs, following tests/unit/test_make_ca.py: the test
    exercises the real script's real logic, but a broken script could only
    damage `tmp_path`. The copy is verified byte-identical below, so "the real
    script" is a claim this fixture proves rather than assumes.
    """
    script = tmp_path / "migrate.sh"
    shutil.copy(MIGRATE_SH, script)
    assert script.read_bytes() == MIGRATE_SH.read_bytes(), (
        "the copy under test must be byte-identical to db/migrate.sh, or these "
        "tests are not testing the script that ships"
    )

    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    for name, body in (("psql", PSQL_STUB), ("pg_isready", PG_ISREADY_STUB)):
        path = stub_dir / name
        path.write_text(body, encoding="utf-8", newline="\n")
        # Git Bash honours the executable bit for scripts it launches via a
        # shebang. Without this the script's `command psql` finds the file and
        # fails with "Permission denied" instead of running it.
        path.chmod(0o755)

    return script, stub_dir, tmp_path / "alter.log"


def run_migrate(harness, existing_roles=(), **passwords):
    """Run the copied db/migrate.sh with `existing_roles` pretending to exist.

    `passwords` supplies FLEET_WRITER_PASSWORD and friends. A key omitted here
    is unset in the child environment, which is the real-world case: the
    gitignored secret.env or .env simply does not carry that line.
    """
    script, stub_dir, log = harness

    env = {
        # The script hard-fails at db/migrate.sh:8 via `:?` without these three.
        "POSTGRES_USER": "fleet",
        "POSTGRES_PASSWORD": "superuserpw",
        "POSTGRES_DB": "fleet",
        # Any value: the stub pg_isready ignores it and the stub psql never
        # connects to anything.
        "PGHOST": "stub-host",
        # The stub directory FIRST, so `command psql` finds the fake. /usr/bin
        # and /bin stay on the end because the script itself needs seq,
        # basename, cat and tr.
        "PATH": f"{stub_dir.as_posix()}:/usr/bin:/bin",
        "HOME": "/tmp",
        "STUB_EXISTING_ROLES": " ".join(existing_roles),
        "STUB_LOG": log.as_posix(),
    }
    env.update(passwords)

    done = subprocess.run(
        [SH, script.as_posix()],
        cwd=script.parent,
        capture_output=True,
        text=True,
        timeout=120,
        # DEVNULL, not inherited: the `psql -c "CREATE TABLE ..."` calls do not
        # redirect stdin, so the stub's `cat` would block on the pytest
        # process's own stdin and hang the suite.
        stdin=subprocess.DEVNULL,
        env=env,
    )
    done.alters = log.read_text(encoding="utf-8") if log.exists() else ""
    return done


ALL_THREE = ("fleet_writer", "grafana_ro", "fleet_api")


# ------------------------------------------------- the harness is honest --


def test_the_harness_runs_the_real_script_with_no_database(harness):
    """Guards the harness itself: it must exercise the real control flow.

    A stub harness is only worth what it actually runs. If a future change made
    the script bail out early — a new required variable, a changed readiness
    check — every test below could pass while exercising nothing. So this pins
    the observable evidence that the script got all the way through: it waits
    for the host, reaches the role-password section, and prints its success
    line.

    Also documents a quirk worth knowing: db/migrate.sh:27 globs the ABSOLUTE
    path `/migrations/*.sql`, which does not exist on a developer machine. The
    glob therefore stays unexpanded, `basename` yields the literal `*.sql`, and
    the migration loop makes one harmless pass that the stub answers with
    silence. The role-password section below it — the part under test — is
    unaffected.
    """
    done = run_migrate(harness, existing_roles=ALL_THREE,
                       FLEET_WRITER_PASSWORD="w",
                       GRAFANA_RO_PASSWORD="g",
                       FLEET_API_PASSWORD="a")
    assert done.returncode == 0, done.stderr
    assert "migrate: waiting for stub-host" in done.stdout
    assert "migrate: up to date" in done.stdout
    # The unexpanded glob, confirmed rather than assumed.
    assert "*.sql" in done.stdout


# --------------------------------------- role absent vs role without password --


def test_absent_roles_are_skipped_and_the_run_succeeds(harness):
    """A database that has not run migration 004 yet must not fail here.

    `db/migrations/004_retention_rollup_state_and_roles.sql` is what creates
    these three roles, so an absent role means 004 has not run — a pre-004
    database, or a 004 that failed earlier in this same script. Failing on that
    would blame the Secret for a migration problem and would make the password
    check depend on migration ordering. This case is deliberately tolerant and
    must stay that way.
    """
    done = run_migrate(harness, existing_roles=())
    assert done.returncode == 0, done.stderr
    for role in ALL_THREE:
        assert f"migrate: role {role} does not exist yet, skipping" in done.stderr
    # No password can have been set on a role that does not exist.
    assert done.alters == "", done.alters
    assert "migrate: up to date" in done.stdout


def test_existing_roles_without_passwords_fail_the_run(harness):
    """The defect, inverted: this is the run that used to report success.

    Three roles exist, no passwords were supplied, and the old code logged "no
    password supplied ... leaving it unset" and exited 0 — so the Job reported
    `Completed` while four pods never started. The run must now fail, and
    `migrate: up to date` must be absent, because that line means "the run
    succeeded" and a line that can appear on a failed run is worth nothing.
    """
    done = run_migrate(harness, existing_roles=ALL_THREE)
    assert done.returncode != 0
    for role in ALL_THREE:
        assert role in done.stderr, role
    # One summary line naming all three, so the operator reads it once.
    assert "these roles exist with no password:" in done.stderr
    summary = [
        line for line in done.stderr.splitlines()
        if "these roles exist with no password:" in line
    ]
    assert len(summary) == 1, summary
    for role in ALL_THREE:
        assert role in summary[0], summary[0]
    # Nothing was altered: a failing run must not half-apply.
    assert done.alters == "", done.alters
    assert "migrate: up to date" not in done.stdout


def test_an_absent_role_is_tolerated_while_an_existing_one_fails(harness):
    """The distinction itself — the test that would have caught the defect.

    Before the change `set_role_password` never asked the database whether the
    role was there, so "role absent" and "role exists with no password" took the
    same branch and both exited 0. Here one role exists with no password and two
    are absent, in a single run: the existing one must fail the run, and the two
    absent ones must not be reported as failures. A regression that collapsed
    the two cases back together would fail this test whichever way it collapsed
    them — either the absent roles would start failing the run, or the existing
    one would stop.
    """
    done = run_migrate(harness, existing_roles=("fleet_writer",))
    assert done.returncode != 0

    summary = [
        line for line in done.stderr.splitlines()
        if "these roles exist with no password:" in line
    ]
    assert len(summary) == 1, done.stderr
    assert "fleet_writer" in summary[0]
    # The absent two are skipped, not accused.
    assert "grafana_ro" not in summary[0], summary[0]
    assert "fleet_api" not in summary[0], summary[0]
    assert "migrate: role grafana_ro does not exist yet, skipping" in done.stderr
    assert "migrate: role fleet_api does not exist yet, skipping" in done.stderr
    assert done.alters == "", done.alters


# ------------------------------------------------------- the happy path --


def test_supplied_passwords_are_set_for_every_role(harness):
    """The success case must really issue the ALTERs, not just exit 0.

    Asserted from the stub's log rather than from the exit code, because "exit
    0" is exactly the signal that lied to us: the original defect exited 0
    having set no passwords at all. One ALTER per role, and the run reports
    success.
    """
    done = run_migrate(harness, existing_roles=ALL_THREE,
                       FLEET_WRITER_PASSWORD="w",
                       GRAFANA_RO_PASSWORD="g",
                       FLEET_API_PASSWORD="a")
    assert done.returncode == 0, done.stderr
    for role in ALL_THREE:
        assert f"ALTER {role}" in done.alters, done.alters
        assert f"migrate: password set for {role}" in done.stdout
    assert done.alters.count("ALTER ") == 3, done.alters
    assert "migrate: up to date" in done.stdout


# ------------------------------------------- one run names every problem --


def test_one_run_names_every_missing_password(harness):
    """An operator must learn about all the missing keys at once.

    `set_role_password` returns 0 on the failure case and the script exits at
    the very end precisely so that every affected role is attempted first. If it
    returned non-zero, `set -e` would abort at the first bad role and the
    operator would fix one key, re-run, and be told about the next one — which
    teaches that the tool is unreliable rather than that the file is short of
    two keys. This is the same house rule `assert_exit_criterion` and
    `assert_env_keys` follow in `fc.sh`.

    Also pins that the one good role is still processed: a failing run must not
    abandon work it could legitimately do.
    """
    done = run_migrate(harness, existing_roles=ALL_THREE,
                       FLEET_WRITER_PASSWORD="w")
    assert done.returncode != 0
    assert "grafana_ro" in done.stderr
    assert "fleet_api" in done.stderr

    summary = [
        line for line in done.stderr.splitlines()
        if "these roles exist with no password:" in line
    ]
    assert len(summary) == 1, done.stderr
    assert "grafana_ro" in summary[0] and "fleet_api" in summary[0], summary[0]

    # fleet_writer had a password, so its ALTER must still have happened.
    assert "ALTER fleet_writer" in done.alters, done.alters
    assert done.alters.count("ALTER ") == 1, done.alters
    assert "migrate: up to date" not in done.stdout


# ------------------------------------------- empty and unset are the same --


def test_an_empty_password_is_treated_as_unset(harness):
    """`KEY=` must fail exactly as a missing key does.

    This is assumption (3) of the change: empty and unset both mean "not
    supplied". `set_role_password` branches on `[ -z "$pw" ]`, which cannot tell
    them apart, and `assert_env_keys` in `fc.sh` enforces the same rule one
    layer earlier. The two layers must not disagree — a guard that waved `KEY=`
    through to a migration that then failed on it would be the worst of both
    designs, and treating `KEY=` as a real password would hand back the silent
    skip this whole change removes.
    """
    done = run_migrate(harness, existing_roles=("fleet_writer",),
                       FLEET_WRITER_PASSWORD="")
    assert done.returncode != 0
    assert "fleet_writer" in done.stderr
    assert done.alters == "", done.alters
    assert "migrate: up to date" not in done.stdout


def test_the_failure_names_the_variable_and_the_fix(harness):
    """The message has to be actionable from inside a container log.

    This failure is most often read in `kubectl logs job/migrate`, with no
    repository to hand, so the log itself must carry the variable name, the
    files to edit, and the consequence of leaving it. The variable name is
    derived from the role (fleet_writer -> FLEET_WRITER_PASSWORD) rather than
    hardcoded, so a fourth role cannot be given a message naming a variable
    that does not exist.
    """
    done = run_migrate(harness, existing_roles=("grafana_ro",))
    assert done.returncode != 0
    assert "GRAFANA_RO_PASSWORD" in done.stderr
    assert "deploy/k8s/overlays/kind/secret.env" in done.stderr
    assert ".env.example" in done.stderr
    # The consequence, not just the fact.
    assert "CreateContainerConfigError" in done.stderr


def test_the_script_is_posix_sh_and_declares_it(harness):
    """Run under `sh`, so a bashism fails the suite instead of the container.

    `db/migrate.sh` runs as `sh /migrate.sh` under Compose
    (`deploy/compose/docker-compose.yml:82`) and as `sh` in the Kubernetes Job.
    Every test in this module invokes it with `sh`, which is what gives that
    coverage; this test pins the shebang so the two cannot drift apart, and
    fails loudly if someone switches the script to bash without revisiting how
    it is launched in both deployments.
    """
    script, _, _ = harness
    first_line = script.read_text(encoding="utf-8").splitlines()[0]
    assert first_line == "#!/usr/bin/env sh", first_line
    assert os.path.basename(SH).startswith("sh"), SH
