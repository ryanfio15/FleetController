#!/usr/bin/env sh
# Applies db/migrations/*.sql in filename order, exactly once each.
#
# Runs as a one-shot Compose service on `up`, and is the same script the
# Kubernetes migration Job will run in Stage 2 — one migration path, not two.
set -eu

: "${POSTGRES_USER:?}" "${POSTGRES_PASSWORD:?}" "${POSTGRES_DB:?}"
PGHOST="${PGHOST:-timescaledb}"
export PGPASSWORD="$POSTGRES_PASSWORD"

psql() { command psql -v ON_ERROR_STOP=1 -h "$PGHOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"; }

echo "migrate: waiting for $PGHOST"
for i in $(seq 1 60); do
    if pg_isready -h "$PGHOST" -U "$POSTGRES_USER" -d "$POSTGRES_DB" >/dev/null 2>&1; then
        break
    fi
    [ "$i" = 60 ] && { echo "migrate: database never became ready" >&2; exit 1; }
    sleep 1
done

psql -c "CREATE TABLE IF NOT EXISTS schema_migrations (
             filename    TEXT PRIMARY KEY,
             applied_at  TIMESTAMPTZ NOT NULL DEFAULT now());"

for file in /migrations/*.sql; do
    name=$(basename "$file")
    applied=$(psql -tAc "SELECT 1 FROM schema_migrations WHERE filename = '$name'")
    if [ "$applied" = "1" ]; then
        echo "migrate: skip $name"
        continue
    fi
    echo "migrate: apply $name"
    # Each migration and its bookkeeping row commit together, so a failure
    # halfway through can never leave a migration recorded but unapplied.
    psql --single-transaction \
         -f "$file" \
         -c "INSERT INTO schema_migrations (filename) VALUES ('$name');"
done

# ------------------------------------------------------------- role passwords --
# The bring-up half of the least-privilege roles (A-127). Migration 004 creates
# `fleet_writer`, `grafana_ro` and `fleet_api` with a NULL password, because a
# migration is checked into git and a password in it is a committed secret. A
# NULL password authenticates over the local socket and loopback only — the
# timescaledb image's pg_hba.conf is `trust` for both and `scram-sha-256` for
# everything else — so every consumer that reaches the database over the pod
# network needs a real password set here, or it crash-loops on auth.
#
# `fleet_exporter` deliberately has no variable: the postgres-exporter sidecar
# connects over 127.0.0.1 inside the timescaledb pod, where `trust` applies, so
# it needs no password and no Secret key.
#
# An unset or empty variable used to mean "skip, and exit 0 anyway". The
# paragraph that used to be here justified that by claiming the contract the
# migrate Job's `optional: true` secretKeyRefs depend on cost nothing more than
# "one role cannot authenticate yet — loud, local and fixable". THAT CLAIM WAS
# FALSE, and it is the defect this section now fixes. Recorded in full because
# the reasoning was plausible and will be re-derived by anyone who does not know
# how it actually played out:
#
# The predicted "loud auth failure" can never happen, because the three
# consumers reference the SAME Secret keys as REQUIRED secretKeyRefs with no
# `optional` at all:
#     deploy/k8s/base/processor.yaml:121-123    FLEET_WRITER_PASSWORD
#     deploy/k8s/base/fleet-api.yaml:88-90      FLEET_API_PASSWORD
#     deploy/k8s/base/grafana.yaml:176-178      GRAFANA_RO_PASSWORD
# A pod whose env refers to a key that is not in the Secret never starts, so it
# never reaches the database and never fails an authentication. Observed on a
# kind cluster with a secret.env that predated the three keys: fleet-api x2,
# grafana and processor — four pods — all sat in CreateContainerConfigError with
#     Error: couldn't find key FLEET_WRITER_PASSWORD in Secret
#     fleet/fleet-db-gchbhcb4ch
# while this script reported "no password supplied ... leaving it unset", exited
# 0, and the Job reported `Completed`. JetStream lag climbed to 459/500 because
# the processor was down. The tolerance bought nothing and cost the one signal
# that would have explained the other four failures.
#
# So the shape of the fix is: distinguish "the role does not exist" (still
# tolerated, see below) from "the role exists and no password was supplied"
# (now a failure that names itself).
#
# `optional: true` IS DELIBERATELY KEPT on the Job's three secretKeyRefs
# (deploy/k8s/base/migrate-job.yaml:230,236,242). The Job is therefore still not
# the thing that blocks on a stale secret.env — but it now FAILS on the real
# condition instead of reporting success, which is what the tolerance was
# supposed to make safe in the first place. Removing `optional: true` was
# considered and rejected: it would turn a stale secret.env into a
# CreateContainerConfigError on the Job that the whole stack waits for via
# `service_completed_successfully`, which is a worse and more confusing failure
# than this one, and it is explicitly outside the agreed scope of this change.
#
# THIS CHECK IS THE BACKSTOP, NOT THE FIRST LINE. `assert_env_keys` in fc.sh now
# refuses `./fc.sh up` and `./fc.sh k8s-apply` before anything is built or
# applied, naming every missing key and the file it is missing from — which is a
# far better place to learn this than a container log. This check covers the
# paths that guard cannot see: a hand-run `kubectl apply -k`, and the FABRIC
# path, which seals its keys with kubeseal and is applied by
# deploy/fabric/fleetctl.py. That file is untouched by this change and has no
# equivalent preflight; it is filed as a finding.
#
# DELIBERATELY NOT DONE here: the empty string is still not a valid password
# (an operator who genuinely wants a passwordless role must change 004, not set
# `KEY=`), and no service's connecting role was changed.

# Accumulates the roles that exist but were handed no password, so that ONE run
# names every one of them. Initialised before the function because `set -u` is
# on and the function appends to it. POSIX sh: plain string concatenation, since
# there are no arrays here.
roles_without_passwords=""

set_role_password() {
    role="$1"
    pw="$2"

    # Note the heredocs rather than `-c`. psql sends a `-c` string to the
    # server *without parsing it itself*, so `:'pw'` would arrive at the server
    # literally and fail with `syntax error at or near ":"`. Variable
    # interpolation only happens for input psql lexes, i.e. stdin or `-f`.
    # Verified both ways against timescale/timescaledb:2.17.2-pg16.
    #
    # The probe now runs BEFORE the empty-password branch, and that extra round
    # trip on the empty path is the entire point of this change: "role absent"
    # and "role exists with no password supplied" are indistinguishable without
    # asking the database, and conflating them is what made the old code exit 0
    # on the second one. One extra query per role, three per run, at bring-up
    # only — against four pods that never start, it is not a cost worth saving.
    exists=$(psql -v role="$role" -tA <<'SQL'
SELECT 1 FROM pg_roles WHERE rolname = :'role';
SQL
)
    if [ "$exists" != "1" ]; then
        # STILL TOLERANT, on purpose. Migration 004_retention_rollup_state_and_roles.sql
        # is what creates these roles, so an absent role means 004 has not run:
        # a pre-004 database, or a 004 that failed earlier in this very script.
        # Failing here would make the password check depend on migration
        # ordering and would turn a first-ever run against an older schema into
        # a hard failure for entirely the wrong reason — and it would mask the
        # actual problem, which is the migration, not the Secret.
        echo "migrate: role $role does not exist yet, skipping" >&2
        return 0
    fi

    if [ -z "$pw" ]; then
        # The role EXISTS and nobody gave us a password for it. This is the
        # condition that used to exit 0 and report success. Name the role, the
        # variable, the consequence and the fix, then record it and return 0 --
        # returning non-zero here would trip `set -e` at the call site and abort
        # before the other two roles were even probed, so one run would name one
        # problem and hide the rest. The run fails at the end instead.
        # The variable name is derived rather than hardcoded so that a fourth
        # role added to the three calls below cannot end up with a message
        # naming the wrong key. fleet_writer -> FLEET_WRITER_PASSWORD. `tr` is
        # POSIX and present in the timescaledb image; sh has no case conversion
        # of its own (${var^^} is a bashism and this script runs under sh).
        key=$(printf '%s' "$role" | tr '[:lower:]' '[:upper:]')_PASSWORD
        echo "migrate: FAILED: role $role exists but no password was supplied" >&2
        echo "migrate:   it comes from \$$key -- a key of the fleet-db Secret on" >&2
        echo "migrate:   Kubernetes, or a line in .env under Compose" >&2
        echo "migrate:   consequence: $role keeps the NULL password migration 004 gave it," >&2
        echo "migrate:   which this image's pg_hba.conf accepts over the local socket and" >&2
        echo "migrate:   loopback ONLY, so every consumer reaching it over the network fails" >&2
        echo "migrate:   fix: set $key -- see the summary at the end of this log" >&2
        roles_without_passwords="$roles_without_passwords $role"
        return 0
    fi

    # psql's own interpolation, not the shell's: `:'pw'` quotes and escapes the
    # value psql already holds as a variable, and `:"role"` quotes it as an
    # identifier. The heredoc is quoted (<<'SQL') so the shell expands nothing
    # in the body. Splicing "$pw" into a SQL literal here would be A-123 on a
    # password — a value containing a single quote would break the run at best,
    # and at worst close the literal and execute the remainder.
    psql -q -v role="$role" -v pw="$pw" <<'SQL'
ALTER ROLE :"role" PASSWORD :'pw';
SQL
    echo "migrate: password set for $role"
}

# All three are attempted before anything exits, so one run names every problem.
# These three lines are also parsed as text by
# tests/unit/test_k8s_security.py:821, whose regex is anchored with ^ and
# expects exactly `set_role_password <role> "${<KEY>:-}"` -- keep them at the
# start of a line and in this form, or that test reports that it "could not find
# migrate.sh's set_role_password calls" and the Job's secretKeyRefs stop being
# checked at all.
set_role_password fleet_writer "${FLEET_WRITER_PASSWORD:-}"
set_role_password grafana_ro   "${GRAFANA_RO_PASSWORD:-}"
set_role_password fleet_api    "${FLEET_API_PASSWORD:-}"

if [ -n "$roles_without_passwords" ]; then
    # exit 1, not 0. Under Kubernetes this makes the Job retry to
    # `backoffLimit: 6` (deploy/k8s/base/migrate-job.yaml:46) and then report
    # `Failed`, which is visible in `./fc.sh k8s-status`. Every retry fails
    # identically, which is CORRECT: a key missing from the Secret is not
    # transient, and a Job that retried into eventual success would be back to
    # hiding the problem. Under Compose, the processor
    # (deploy/compose/docker-compose.yml:141) and fleet-api (:224) both gate on
    # `migrate: {condition: service_completed_successfully}`, so a failing
    # migrate correctly stops both from starting rather than letting them
    # crash-loop on authentication against a NULL-password role.
    #
    # Note what is NOT printed above this point: "migrate: up to date". That
    # line means the run succeeded, and it must never be printed by a run that
    # then fails -- the whole family of defects this change belongs to is
    # commands that report success whatever happened.
    echo "migrate: FAILED -- these roles exist with no password:$roles_without_passwords" >&2
    echo >&2
    echo "Each of them keeps the NULL password migration 004 created it with." >&2
    echo "A NULL password authenticates over the local socket and loopback only," >&2
    echo "so every consumer that reaches this database over the network will fail" >&2
    echo "to authenticate -- or, on Kubernetes, will not start at all: the three" >&2
    echo "consumers read the same Secret keys as REQUIRED secretKeyRefs" >&2
    echo "(deploy/k8s/base/processor.yaml:121-123," >&2
    echo " deploy/k8s/base/fleet-api.yaml:88-90," >&2
    echo " deploy/k8s/base/grafana.yaml:176-178) and go" >&2
    echo "CreateContainerConfigError with \"couldn't find key ... in Secret\"." >&2
    echo >&2
    echo "FIX -- supply the missing password(s):" >&2
    echo "  Kubernetes:  add the key(s) to deploy/k8s/overlays/kind/secret.env," >&2
    echo "               copying the names from" >&2
    echo "               deploy/k8s/overlays/kind/secret.env.example," >&2
    echo "               then re-run ./fc.sh k8s-apply" >&2
    echo "  Compose:     add the key(s) to .env, copying the names from" >&2
    echo "               .env.example, then re-run ./fc.sh up" >&2
    echo >&2
    echo "./fc.sh up and ./fc.sh k8s-apply now refuse to run at all on a short" >&2
    echo "env file and will name every missing key before anything is applied;" >&2
    echo "reaching this message means that guard was bypassed (a hand-run" >&2
    echo "kubectl apply, or the FABRIC path)." >&2
    exit 1
fi

echo "migrate: up to date"
