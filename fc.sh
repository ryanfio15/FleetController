#!/usr/bin/env bash
# FleetController task runner.
#
# Primary entrypoint, because `make` is not present on a default Windows
# install. The Makefile delegates here, so both work.
#
#   ./fc.sh up            build and start the Stage 0 stack
#   ./fc.sh down          stop, keep volumes
#   ./fc.sh nuke [--yes]  stop and delete volumes (fresh database); confirms first
#   ./fc.sh logs [svc]    tail logs
#   ./fc.sh ps            service status
#   ./fc.sh scale N       run N simulated vehicles
#   ./fc.sh scale-processor N   run N processor replicas (the KEDA rehearsal)
#   ./fc.sh fault KIND    restart sims with an injected fault
#   ./fc.sh psql          open a shell on the database
#   ./fc.sh verify        assert the Stage 0 exit criterion (non-zero on failure)
#   ./fc.sh certs [N]     generate the local CA and N vehicle certs
#   ./fc.sh test          run the test suite
#
# Kubernetes (Stage 2). Needs kind, helm and kubectl on PATH.
#
#   ./fc.sh k8s-up        create the kind cluster, install deps, build, apply
#   ./fc.sh k8s-cluster   create the kind cluster only
#   ./fc.sh k8s-deps      install cert-manager, csi-driver, KEDA, metrics, ingress
#   ./fc.sh k8s-build     build the service images
#   ./fc.sh k8s-load      side-load the images into the kind nodes
#   ./fc.sh k8s-push [tag]  build and push the images to GHCR (for FABRIC)
#   ./fc.sh k8s-apply     render the overlay and apply it
#   ./fc.sh k8s-diff      show what an apply would change
#   ./fc.sh k8s-status    pods, autoscalers and certificates at a glance
#   ./fc.sh k8s-verify    check the Stage 0 exit criterion, on the cluster
#   ./fc.sh k8s-scale N   run N simulated vehicles
#   ./fc.sh k8s-psql      psql on the cluster database
#   ./fc.sh k8s-logs SVC  tail a workload's logs
#   ./fc.sh k8s-down      delete the kind cluster
#
# Target the FABRIC cluster instead of kind with:  K8S_OVERLAY=fabric
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
COMPOSE_FILE="$ROOT/deploy/compose/docker-compose.yml"
cd "$ROOT"

# --- Kubernetes settings ---------------------------------------------------
# Pinned on purpose. Bump these deliberately rather than discovering a new
# version mid-debug.
CERT_MANAGER_VERSION="v1.16.2"
KEDA_VERSION="2.16.1"
METRICS_SERVER_VERSION="v0.7.2"
INGRESS_NGINX_VERSION="controller-v1.12.0"
# RKE2 does not ship a storage provisioner — local-path is a k3s component, not
# an RKE2 one. Without it the cluster has no StorageClass at all and every PVC
# in the fabric overlay stays Pending.
LOCAL_PATH_VERSION="v0.0.31"

KIND_CLUSTER="${KIND_CLUSTER:-fleet}"
K8S_OVERLAY="${K8S_OVERLAY:-kind}"
K8S_NS="fleet"
IMAGE_PREFIX="${IMAGE_PREFIX:-ghcr.io/ryanfio15/fleetcontroller}"
IMAGE_TAG="${IMAGE_TAG:-dev}"
SERVICES="ingest-api stream-processor vehicle-sim fleet-api web-ui"

k() { kubectl -n "$K8S_NS" "$@"; }

kz() {
    # --load-restrictor is not optional here. The configMapGenerators in
    # deploy/k8s/base read db/, deploy/envoy/ and deploy/grafana/ directly so
    # that there is only ever one copy of each shared file, and kustomize
    # refuses to read above its own root without this. `kubectl apply -k` has no
    # equivalent flag, which is why everything below pipes through apply -f -.
    kubectl kustomize --load-restrictor LoadRestrictionsNone \
        "$ROOT/deploy/k8s/overlays/$K8S_OVERLAY"
}

show_help() {
    # Print the header block: every comment line from line 3 until the first
    # line that is not a comment.
    awk 'NR>2 && /^#/ { sub(/^# ?/, ""); print; next } NR>2 { exit }' "$0"
}

die() { echo "$*" >&2; exit 2; }

# --- argument validation ---------------------------------------------------
# `${1:?usage}` only checks non-emptiness. `./fc.sh scale abc` used to reach
# `docker compose --scale vehicle-sim=abc`, and `make-ca.sh abc` evaluated
# $((COUNT - 1)) with COUNT unset -> `seq 0 -1` -> zero certs issued, exit 0,
# and a cheerful "Wrote 1 leaf certs".
require_positive_int() {
    local value="$1" what="$2"
    [[ "$value" =~ ^[1-9][0-9]*$ ]] \
        || die "$what must be a positive integer, got '$value'"
}

# How many vehicles the database actually knows about, read out of the seed
# migration rather than restated here. The fleet size is three coupled numbers
# -- SIM_MAX_VEHICLES, the 003 seed, and the overlay's `replicas` -- and the
# coupling was written down nowhere; a fourth hardcoded copy would be one more
# thing to drift.
seed_fleet_size() {
    local seed="$ROOT/db/migrations/003_vehicle_ids_ordinal.sql" last
    last="$(sed -n 's/.*generate_series(0, *\([0-9][0-9]*\)).*/\1/p' "$seed" 2>/dev/null \
        | tail -1)"
    if [[ "$last" =~ ^[0-9]+$ ]]; then
        echo $(( last + 1 ))
    else
        echo 50
    fi
}

# readings.vehicle_id is a foreign key to vehicles, so a vehicle_id past the
# seed is accepted by ingest with **202** -- it checks CN/body equality, not
# existence -- and then discarded by the processor on every delivery. Silent
# total data loss behind a success code.
#
# SIM_MAX_VEHICLES can only ever *lower* this cap. Letting it raise the cap
# would reimplement the exact trap A-304 is about: the sim's own exhaustion
# message used to advise raising it, and following that advice is what produces
# the unseeded ids.
require_fleet_size() {
    local n="$1" seed cap
    require_positive_int "$n" "vehicle count"
    seed="$(seed_fleet_size)"
    cap="${SIM_MAX_VEHICLES:-$seed}"
    if (( cap > seed )); then
        cap="$seed"
    fi
    if (( n > cap )); then
        echo "Refusing to run $n vehicles: the cap is $cap." >&2
        echo >&2
        echo "db/migrations/003_vehicle_ids_ordinal.sql seeds sim-car-0..$((seed - 1))," >&2
        echo "and readings.vehicle_id is a foreign key to vehicles. A sim past that" >&2
        echo "seed gets a 202 from ingest and is then dropped by the processor, so" >&2
        echo "its data is lost with nothing reporting it." >&2
        echo >&2
        echo "To run more, extend the seed migration first. Raising" >&2
        echo "SIM_MAX_VEHICLES on its own cannot lift this cap." >&2
        exit 2
    fi
}

# How many sims are actually running.
#
# SIM_COUNT is the *declared* fleet size; `./fc.sh scale N` changes the running
# one without writing it back. Comparing against SIM_COUNT therefore made
# `./fc.sh scale 50 && ./fc.sh verify` report "FAIL: vehicles = 50, expected 3"
# on a perfectly healthy fleet -- and a gate that false-fails on the project's
# flagship demo step is a gate people learn to ignore, which is the outcome the
# finding exists to prevent. k8s-verify asks the cluster for the same reason.
#
# Falls back to the declared size when nothing is running, which then fails the
# readings check anyway and says so.
running_sim_count() {
    local n
    n="$(dc ps -q vehicle-sim 2>/dev/null | grep -c . || true)"
    [[ "$n" =~ ^[1-9][0-9]*$ ]] || n="${SIM_COUNT:-3}"
    echo "$n"
}

# --- the exit criterion ----------------------------------------------------
# One copy of the query and one copy of the assertions, shared by `verify` and
# `k8s-verify`. They were duplicated prose before, and both of them only
# *printed* the word PASS: a stalled pipeline, one 400 s behind, and zero rows
# all exited 0, so the most important gate in plan §3 was a human squinting at
# a table and could not be used in CI, in k8s-up or by fleetctl.py.
#
# coalesce on seconds_behind matters: with no rows at all, max(ts) is NULL and
# an un-coalesced expression yields an empty field that reads as "fine".
EXIT_CRITERION_SQL="SELECT count(*) || '|' || count(DISTINCT vehicle_id) || '|' || coalesce(round(extract(epoch FROM now() - max(ts))::numeric, 1), 99999) FROM readings WHERE ts > now() - INTERVAL '1 minute';"

EXIT_CRITERION_TABLE_SQL="\\pset border 2
SELECT count(*)                       AS readings_last_minute,
       count(DISTINCT vehicle_id)     AS vehicles,
       round(extract(epoch FROM now() - max(ts))::numeric, 1) AS seconds_behind
FROM readings
WHERE ts > now() - INTERVAL '1 minute';

SELECT vehicle_id, metric, round(value::numeric, 2) AS value, ts
FROM readings
WHERE ts > now() - INTERVAL '1 minute' AND metric IN ('speed','coolant_temp')
ORDER BY ts DESC LIMIT 6;"

# assert_exit_criterion <row> <expected_vehicles>
# <row> is "readings|vehicles|seconds_behind" as printed by psql -tAq.
# Returns 0 on PASS, 1 on FAIL, and names every check that failed.
assert_exit_criterion() {
    local row expected readings vehicles behind failed=0
    row="$(printf '%s' "$1" | tr -d '[:space:]')"
    expected="$2"

    IFS='|' read -r readings vehicles behind <<<"$row"

    if [[ ! "${readings:-}" =~ ^[0-9]+$ || ! "${vehicles:-}" =~ ^[0-9]+$ ]]; then
        echo "FAIL: no usable result from the database (got '$row')" >&2
        return 1
    fi

    if (( readings == 0 )); then
        echo "FAIL: readings_last_minute = $readings, expected > 0" >&2
        failed=1
    fi
    # awk, not bash: seconds_behind is fractional and bash has no float compare.
    if ! awk -v b="${behind:-99999}" 'BEGIN { exit !(b < 5) }'; then
        echo "FAIL: seconds_behind = ${behind:-?}, expected < 5" >&2
        failed=1
    fi
    if (( vehicles != expected )); then
        # A silently shrunken fleet (a leaked ordinal, a crashed sim with no
        # restart policy) used to pass this gate unnoticed.
        echo "FAIL: vehicles = $vehicles, expected $expected" >&2
        failed=1
    fi

    if (( failed )); then
        return 1
    fi
    echo "PASS: $readings readings in the last minute from $vehicles vehicles, ${behind}s behind."
    return 0
}

# --- env-file preflight ----------------------------------------------------
# WARNING TO ANYONE INSERTING LINES INTO THIS FILE. Several comments below cite
# fc.sh's OWN line numbers. The anchors they point at are the `.env` copy block,
# the `set -a; . ./.env; set +a` source line, and the fabric refusal inside the
# `k8s-apply` arm — all of which sit below this block, so inserting anything
# here shifts every one of them. A stale citation is invisible: the number still
# resolves to a real line, just the wrong one, so nothing errors and no test
# fails. This already happened twice while writing this change. AFTER INSERTING,
# re-verify every `fc.sh:NNN` citation in this file (`grep -n 'fc.sh:[0-9]' fc.sh`
# finds them) and print each cited line to confirm it still says what the comment
# claims.
#
# assert_env_keys <file> <key>...
# Returns 0 when every named key is present in <file> with a non-empty value,
# 1 otherwise, naming EVERY offending key in one pass. Diagnostics go to
# stderr; success is silent (k8s-apply and up are already chatty, and a guard
# that prints on the happy path trains people to stop reading it).
#
# It `return`s and never `exit`s, mirroring assert_exit_criterion above
# (fc.sh:185) so the caller owns the exit and so the function is testable by
# sourcing — see the BASH_SOURCE guard below and tests/unit/test_fc_sh.py.
#
# THE FAILURE MODE THIS PREVENTS, concretely.
#   Three Postgres role passwords -- FLEET_WRITER_PASSWORD, FLEET_API_PASSWORD,
#   GRAFANA_RO_PASSWORD -- can be entirely absent from an env file while every
#   layer reports success:
#     1. deploy/k8s/base/migrate-job.yaml:225-242 reads all three via
#        secretKeyRef with `optional: true`, so a missing key is not an error
#        at pod admission for the Job.
#     2. HISTORICAL -- this is the hole, and it is why this guard exists; it is
#        NOT how db/migrate.sh behaves now. set_role_password used to treat
#        unset/empty as "skip", log "migrate: no password supplied for <role>,
#        leaving it unset", and return 0. The script exited 0, so the Job
#        reported `Completed`.
#        AS OF THIS CHANGE: db/migrate.sh probes for the role first and fails
#        on exactly that condition -- role exists, no password supplied -- after
#        attempting all three roles, so one run names every one of them and the
#        Job goes `Failed` instead of `Completed`.
#     3. The three consumers reference the SAME keys as REQUIRED secretKeyRefs
#        (no `optional`): deploy/k8s/base/processor.yaml:121-123,
#        deploy/k8s/base/fleet-api.yaml:88-90,
#        deploy/k8s/base/grafana.yaml:176-178.
#   Observed live on a kind cluster: fleet-api x2, grafana and processor all
#   sat in CreateContainerConfigError with
#       Error: couldn't find key FLEET_WRITER_PASSWORD in Secret
#       fleet/fleet-db-gchbhcb4ch
#   while the migrate Job reported success, and JetStream lag climbed to
#   459/500 because the processor never started. The only layer that could
#   have named the root cause -- migrate.sh -- is the one that stayed quiet.
#   This guard is the layer that refuses the apply before any of that happens.
#
# WHY fc.sh:553-556 IS NOT ENOUGH.
#   That block copies .env.example to .env only when .env is ABSENT. It never
#   reconciles an existing .env against the example, so a .env created before a
#   key was added to .env.example stays silently short of that key forever.
#   That is exactly how the local Compose stack ends up running with no
#   fleet_writer and no grafana_ro password: the file exists, so nothing looks
#   wrong. The guard must therefore check keys, not file existence.
#
# WHY EMPTY AND UNSET ARE IDENTICAL HERE.
#   db/migrate.sh's set_role_password branches on `[ -z "$pw" ]`, which cannot
#   distinguish `KEY=` from an unset KEY. Treating them differently here would
#   let `KEY=` pass this guard and then be skipped downstream -- reintroducing
#   the silent path this function exists to close. If migrate.sh ever starts
#   accepting the empty string as a real password, this must change with it.
#
# WHY THE FILE IS GREPPED AND NEVER SOURCED.
#   Sourcing an operator's env file to validate it would execute whatever is in
#   it, and `set -a; . ./.env; set +a` at fc.sh:557 is already a documented trap:
#   CLAUDE.md's quick reference records that `./fc.sh test` exports
#   INGEST_ALLOW_INSECURE_IDENTITY=true into pytest and fails three identity
#   tests. A validator that inherits that behaviour would be worse than no
#   validator. Pure text matching also means the guard works on a file that
#   would not even parse as shell.
#
# INVARIANT: the remediation pointer is "<file>.example".
#   True for both call sites: .env -> .env.example, and
#   deploy/k8s/overlays/kind/secret.env -> .../secret.env.example. A THIRD call
#   site whose example file is named differently must not use this function
#   unchanged -- it would print a path that does not exist. Check this before
#   adding a caller.
#
# MATCHING RULES (pinned by tests/unit/test_fc_sh.py):
#   KEY=value      present   (leading whitespace tolerated)
#   KEY=           MISSING   (empty == unset, see above)
#   #KEY=value     MISSING   -- a commented-out line does not count. This is
#                 the real-world case: an operator comments a key out while
#                 debugging and the stack then runs without that role password.
#   KEY=value<CR>  present; a lone CR after `=` is [:space:] and so reads as
#                 empty, which is the right answer for a CRLF file.
#   Keys are assumed to be plain environment-variable names ([A-Z0-9_]); they
#   are interpolated into an ERE and are NOT escaped.
#
# ERROR TEXT IS LOAD-BEARING. The phrase `missing or empty required key(s):` is
# pinned by tests/unit/test_fc_sh.py and quoted verbatim by db/README.md,
# deploy/README.md, deploy/k8s/overlays/kind/README.md and
# deploy/k8s/overlays/kind/secret.env.example, so that an operator who pastes
# the error into a search finds the explanation. Do not reword it. The
# missing-file case prints `<file>: no such file` AND the same summary line, so
# one searchable phrase covers both cases.
#
# DELIBERATELY NOT DONE:
#   - No value validation. Presence and non-emptiness only. Length, entropy and
#     "is this actually the password the database has" are out of reach from
#     here, and a guard that guesses at value quality would produce false
#     failures on legitimate files.
#   - It never writes to the operator's env file. Auto-appending a generated
#     password would mean this script mints credentials, and the human's .env
#     and deploy/k8s/overlays/kind/secret.env are gitignored operator-owned
#     files; silently editing them would be worse than failing loudly.
#   - It does NOT cover the FABRIC overlay. deploy/k8s/overlays/fabric seals its
#     keys with kubeseal, and k8s-apply refuses the fabric overlay outright at
#     fc.sh:979-994, so there is no call site for this check on that path. The
#     fabric path therefore KEEPS the silent skip described above. The
#     equivalent check would have to live in deploy/fabric/fleetctl.py, which
#     this change does not touch at all; it is filed as a finding instead.
assert_env_keys() {
    local file="$1"; shift
    local example="$file.example"
    local key missing=() failed=0

    if [[ ! -f "$file" ]]; then
        # Still enumerate every requested key rather than stopping at the
        # missing file: the operator's next action is to create the file WITH
        # those keys, and a bare "no such file" does not tell them which.
        echo "$file: no such file" >&2
        failed=1
        missing=("$@")
    else
        for key in "$@"; do
            # ^[[:space:]]*KEY=[[:space:]]*[^[:space:]] -- anchored so a
            # commented-out `#KEY=` cannot match, and requiring one
            # non-whitespace character after `=` so `KEY=` counts as missing.
            if ! grep -Eq "^[[:space:]]*$key=[[:space:]]*[^[:space:]]" -- "$file"; then
                missing+=("$key")
                failed=1
            fi
        done
    fi

    if (( failed )); then
        # One line, keys space separated, in the order the caller passed them.
        echo "$file: missing or empty required key(s): ${missing[*]}" >&2
        echo >&2
        echo "Copy the missing keys and fill in values from:" >&2
        echo "    $example" >&2
        echo >&2
        echo "What this guard is saving you from:" >&2
        echo "db/migrate.sh now FAILS on this rather than skipping it, so the" >&2
        echo "migrate Job retries to backoffLimit: 6 and reports Failed, and" >&2
        echo "every consumer that references these keys as a REQUIRED" >&2
        echo "secretKeyRef -- deploy/k8s/base/processor.yaml:121-123," >&2
        echo "deploy/k8s/base/fleet-api.yaml:88-90," >&2
        echo "deploy/k8s/base/grafana.yaml:176-178 -- never starts, going" >&2
        echo "CreateContainerConfigError with \"couldn't find key" >&2
        echo "FLEET_WRITER_PASSWORD in Secret fleet/fleet-db-<hash>\"." >&2
        echo "This guard exists to tell you that HERE, with the file path and" >&2
        echo "the key names in hand, instead of from inside a container log." >&2
        return 1
    fi
    return 0
}

# --- kube-context preflight ------------------------------------------------
# assert_kube_context <overlay>
# Returns 0 when it is safe to apply <overlay> to the CURRENT kubectl context,
# 1 otherwise. Diagnostics go to stderr; success is silent, for the same reason
# assert_env_keys above is silent on the happy path -- k8s-apply is already
# chatty and a guard that prints when nothing is wrong trains people to stop
# reading it.
#
# It `return`s and never `exit`s, mirroring assert_env_keys and
# assert_exit_criterion (fc.sh:185) so the caller owns the exit code and so the
# function is testable by sourcing -- see the BASH_SOURCE guard below and
# tests/unit/test_fc_sh.py. That is also why this is a function at all and why
# it sits HERE: it must be defined above the `case` dispatch so the k8s-apply
# arm can call it, and above the `return 0` in the BASH_SOURCE guard so that
# sourcing fc.sh defines it and a test can drive it with no cluster present.
#
# THE INCIDENT THIS PREVENTS, concretely.
#   The `kind` overlay was applied to the live five-node FABRIC cluster.
#   K8S_OVERLAY defaults to `kind` (fc.sh:57) while KUBECONFIG pointed at
#   FABRIC, and nothing in this script noticed: the apply succeeded, exit 0.
#   The evidence afterwards:
#     1. `:dev` image tags on every workload, which only the kind overlay
#        produces -- the fabric overlay carries an IMAGE_TAG placeholder that
#        fleetctl.py substitutes.
#     2. A kustomize-hashed `fleet-db-<hash>` Secret, which ONLY the kind
#        overlay's `secretGenerator` can produce. The fabric overlay has no
#        secretGenerator at all; its sealed-secret entry is commented out in
#        deploy/k8s/overlays/fabric/kustomization.yaml.
#     3. Every Deployment lost its `nodeSelector`, because the kind overlay has
#        no placement.yaml. Server-side the field was simply gone.
#   The consequences of (3) and (2):
#     - `processor` scheduled onto the cp-1 CONTROL-PLANE node.
#     - `ingest` spread off the edge tier, i.e. off the node whose address is
#       the only one in the server certificate.
#     - The database roles' passwords diverged from the Secret the clients
#       read, producing `FATAL: password authentication failed for user
#       "fleet_writer"` and the same for `"fleet_api"`.
#   Net: a 22-hour pipeline outage with 119k messages backed up in JetStream.
#
# WHY THE `kind-` PREFIX IS THE TEST.
#   kind names its own contexts `kind-<cluster>` (KIND_CLUSTER defaults to
#   `fleet`, so `kind-fleet`). Matching the prefix therefore needs no API
#   round-trip: it reads local kubeconfig state only, which means the guard
#   still works with the cluster's API server down or unreachable through a
#   tunnel -- exactly the conditions under which someone is most likely to be
#   fumbling contexts in the first place.
#
# ACCEPTED CONSEQUENCE: this also refuses a third, non-kind cluster -- a remote
# dev cluster, a managed cluster, anything. That is CORRECT, not a bug. The
# kind overlay's secretGenerator and its missing placement.yaml are wrong for
# any cluster that is not the local kind one, not just for FABRIC.
#
# THE OVERRIDE: FC_ALLOW_FOREIGN_CONTEXT=1 skips the refusal and warns loudly.
#   It exists because a RENAMED kind context must not be a dead end -- a
#   developer who created their cluster outside ./fc.sh k8s-up, or renamed the
#   context, would otherwise have no way through. It warns rather than passing
#   silently because an override nobody can see in the output is an override
#   nobody remembers using, and this is documented here rather than in the `#`
#   help block at the top of this file, because inserting lines there shifts
#   every fc.sh:NNN citation in the repository.
#
# DELIBERATELY NOT DONE:
#   - An EXACT match against `kind-${KIND_CLUSTER}` was considered and
#     rejected. KIND_CLUSTER is overridable (fc.sh:56), and a developer with a
#     second kind cluster -- `kind-scratch` while `KIND_CLUSTER=fleet` -- would
#     be blocked from applying to a cluster the overlay is entirely correct
#     for. The prefix is the chosen trade: it catches the cross-cluster
#     mistake, which is the expensive one, and tolerates the multi-kind case,
#     which is harmless. To adopt the exact match, there would have to be a
#     single canonical local cluster name that nothing overrides.
#   - No inspection of the CLUSTER itself -- node count, a FABRIC-only node
#     label, the RKE2 version. All of those need a reachable API server and a
#     round-trip, and this guard must work before kubectl can talk to
#     anything. A guard that fails open when the cluster is unreachable is not
#     a guard.
#   - Only the `kind` overlay is checked. The fabric overlay never reaches
#     here: the k8s-apply arm exits 2 at its top (fc.sh:979-994). A future
#     THIRD overlay has no known context-naming convention, so it is
#     deliberately UNGUARDED rather than guessed at -- inventing a convention
#     here would be a guard that refuses correct applies.
#   - The read-only arms (k8s-diff, k8s-status, k8s-verify, k8s-psql, k8s-logs)
#     and the image-only arms (k8s-build, k8s-load, k8s-push) are NOT guarded,
#     for the same reason the DELIBERATELY NOT GUARDED paragraph in the
#     k8s-apply arm gives about secret.env: guarding a read-only command would
#     fail the very `k8s-diff` an operator ran to find out what is wrong, and
#     reading the wrong cluster is recoverable in a way that writing to it is
#     not. k8s-apply is the single point at which a wrong context becomes a
#     wrong cluster.
assert_kube_context() {
    local overlay="${1:-}" ctx

    # Not the kind overlay: nothing to check. See DELIBERATELY NOT DONE above
    # -- fabric is already refused by the arm, and a third overlay has no
    # convention to match against.
    if [[ "$overlay" != "kind" ]]; then
        return 0
    fi

    # ${FC_ALLOW_FOREIGN_CONTEXT:-} and not $FC_ALLOW_FOREIGN_CONTEXT: this
    # script runs under `set -u`, so referencing an unset variable aborts the
    # whole run instead of taking this branch.
    if [[ "${FC_ALLOW_FOREIGN_CONTEXT:-}" == "1" ]]; then
        ctx="$(kubectl config current-context 2>/dev/null || true)"
        echo "FC_ALLOW_FOREIGN_CONTEXT=1: applying the '$overlay' overlay to" >&2
        echo "context '${ctx:-<none>}' without checking it. You asked for this." >&2
        return 0
    fi

    # A missing binary and an empty context read identically once you are
    # looking at a blank string, so they are separated here. This one is a
    # precondition failure, not a wrong-cluster failure.
    if ! command -v kubectl >/dev/null 2>&1; then
        echo "kubectl is not on PATH, so the current context cannot be read." >&2
        echo "Install kubectl, or set FC_ALLOW_FOREIGN_CONTEXT=1 to skip this" >&2
        echo "check -- though an apply is about to need kubectl anyway." >&2
        return 1
    fi

    # `|| true` is load-bearing under `set -euo pipefail`: `kubectl config
    # current-context` exits 1 when no current context is set, which would
    # abort the script here and print none of the message below.
    ctx="$(kubectl config current-context 2>/dev/null || true)"

    if [[ -z "$ctx" ]]; then
        echo "No current kubectl context is set, so there is nothing to apply" >&2
        echo "the '$overlay' overlay to. Pick one:" >&2
        echo >&2
        echo "    kubectl config get-contexts" >&2
        echo "    kubectl config use-context kind-$KIND_CLUSTER" >&2
        return 1
    fi

    if [[ "$ctx" != kind-* ]]; then
        echo "Refusing to apply the '$overlay' overlay to context '$ctx'." >&2
        echo >&2
        echo "The kind overlay is only correct for a kind cluster. Its" >&2
        echo "secretGenerator mints a fresh fleet-db-<hash> Secret, and it has" >&2
        echo "no placement.yaml, so applying it elsewhere strips every" >&2
        echo "nodeSelector and rotates the database passwords out from under" >&2
        echo "the clients that read them. That is a 22-hour outage on FABRIC:" >&2
        echo "processor landed on the control-plane node and every client got" >&2
        echo "FATAL: password authentication failed for user \"fleet_writer\"." >&2
        echo >&2
        echo "K8S_OVERLAY defaults to 'kind' (fc.sh:57) while KUBECONFIG can" >&2
        echo "point anywhere, which is how the two get crossed." >&2
        echo >&2
        echo "To apply to kind, switch context:" >&2
        echo "    kubectl config get-contexts" >&2
        echo "    kubectl config use-context kind-$KIND_CLUSTER" >&2
        echo >&2
        echo "To deploy to FABRIC, use fleetctl.py, which fills the overlay's" >&2
        echo "address placeholders from the live slice:" >&2
        echo "    python deploy/fabric/fleetctl.py up --only app" >&2
        echo >&2
        echo "If '$ctx' really is a kind cluster under another name:" >&2
        echo "    FC_ALLOW_FOREIGN_CONTEXT=1 ./fc.sh k8s-apply" >&2
        return 1
    fi

    return 0
}

# Sourcing this file defines the helpers above and dispatches nothing. That is
# what lets tests/unit/test_fc_sh.py assert the exit criterion and the argument
# guards against synthetic input, with no stack running and no Docker involved —
# a gate nobody can execute is a gate nobody can trust.
if [[ "${BASH_SOURCE[0]}" != "$0" ]]; then
    return 0
fi

if [[ ! -f .env ]]; then
    echo "No .env found — copying .env.example"
    cp .env.example .env
fi
set -a; . ./.env; set +a

dc() { docker compose --env-file "$ROOT/.env" -f "$COMPOSE_FILE" "$@"; }

cmd="${1:-help}"
shift || true

case "$cmd" in
  up)
    # Refuse to build or start anything on a .env that is short of a role
    # password.
    #
    # HISTORICAL, and why this guard exists: `./fc.sh up` used to succeed, the
    # migrate service exited 0 after logging "no password supplied for <role>,
    # leaving it unset", and the stack then ran with fleet_writer and/or
    # grafana_ro having NO password set, so nothing failed until a consumer
    # tried to authenticate. The cluster version of the same hole put four pods
    # (fleet-api x2, grafana, processor) into CreateContainerConfigError while
    # the migrate Job still reported `Completed`.
    #
    # AS OF THIS CHANGE db/migrate.sh fails on that condition instead, so the
    # migrate service exits 1 and the processor and fleet-api -- which gate on
    # `migrate: {condition: service_completed_successfully}` at
    # deploy/compose/docker-compose.yml:141 and :224 -- correctly never start.
    # That is a much better failure, but it is still a failure discovered from
    # inside a container log after a full image build. This guard moves it to
    # before the build, with the file path and the key names in hand. See the
    # comment on assert_env_keys above and the k8s-apply arm below.
    #
    # KEY-LIST ASYMMETRY, ON PURPOSE. This list has five keys; the k8s-apply
    # arm's has six. FLEET_API_PASSWORD is absent here because Compose's
    # fleet-api connects as the SUPERUSER:
    #   deploy/compose/docker-compose.yml:226 ->
    #     FLEET_DB_DSN: postgresql://${POSTGRES_USER}:${POSTGRES_PASSWORD}@...
    # whereas the cluster's deploy/k8s/base/fleet-api.yaml:128 connects as
    # `fleet_api`. Requiring FLEET_API_PASSWORD here would fail the guard on a
    # key that nothing in Compose reads. DO NOT "fix" this list by adding it --
    # the drift is in the DSNs, not here. The same note is recorded in
    # .env.example, per CLAUDE.md Rule 1's requirement that a value coupled
    # across two files says so in both places. The rest of the list is what
    # Compose actually reads: migrate gets FLEET_WRITER_PASSWORD and
    # GRAFANA_RO_PASSWORD (docker-compose.yml:77-78), the processor's DSN uses
    # ${FLEET_WRITER_PASSWORD} (line 173), and Grafana's FC_DB_PASSWORD uses
    # ${GRAFANA_RO_PASSWORD} (line 310).
    #
    # ORDERING FACT: `.env` has ALREADY been sourced by `set -a; . ./.env;
    # set +a` at fc.sh:557, before any case arm runs. This guard therefore
    # cannot and does not prevent that export -- it prevents the build and the
    # start. Moving the guard earlier would not help either, since the export is
    # unconditional and happens for every subcommand.
    #
    # The fresh-clone path is unaffected: when .env is absent, fc.sh:553-556
    # copies .env.example wholesale, so every key is present and this passes.
    #
    # exit 2, not 1: 2 is what die() uses in this script for a precondition or
    # usage failure, which is what a short env file is. exit 1 is reserved for
    # `verify`/`k8s-verify`, where the assertion is about a stack that is
    # actually running. Tested explicitly with `if ! ...` rather than left to
    # `set -e` so the exit code is chosen here and is visible at the call site.
    if ! assert_env_keys "$ROOT/.env" \
         POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB \
         FLEET_WRITER_PASSWORD GRAFANA_RO_PASSWORD; then
        # Nothing further printed on purpose: assert_env_keys has already named
        # every missing key, the file, its .example and the consequence.
        exit 2
    fi
    dc up -d --build
    echo
    echo "  Web UI     http://localhost:${WEB_UI_PORT:-8088}/"
    echo "  Fleet API  http://localhost:${FLEET_API_PORT:-8081}/api/v1/vehicles"
    echo "  Grafana    http://localhost:${GRAFANA_PORT:-3000}/grafana/d/fc-fleet-overview"
    echo "  Ingest     http://localhost:8080/healthz"
    echo "  NATS       http://localhost:8222/jsz?streams=1"
    echo "  Postgres   localhost:5432  (user: $POSTGRES_USER)"
    echo
    echo "Give it ~20s for the first readings, then: ./fc.sh verify"
    ;;

  down) dc down ;;

  nuke)
    # `down -v` erases the database, the durable JetStream buffer and every
    # demo artefact. It is one slash away from `down` in README.md:57 and
    # exposed as `make nuke`, so it asks first.
    if [[ "${1:-}" != "--yes" ]]; then
        echo "This deletes the fleetcontroller volumes:"
        echo "  - timescale-data  the whole database"
        echo "  - nats-data       the durable JetStream buffer"
        echo "  - sim-identity    the ordinal claims"
        echo "There is no undo. Re-run with --yes to skip this prompt."
        echo
        read -r -p "Type 'nuke' to confirm: " reply || reply=""
        [[ "$reply" == "nuke" ]] || die "Aborted; volumes intact."
    fi
    dc down -v
    ;;

  ps)   dc ps ;;
  logs) dc logs -f --tail=100 "$@" ;;

  scale)
    n="${1:?usage: ./fc.sh scale N}"
    require_fleet_size "$n"
    # "the fleet grows from 3 to 50 cars by changing one number"
    dc up -d --no-recreate --scale vehicle-sim="$n" vehicle-sim
    echo "Running $n simulated vehicles."
    ;;

  scale-processor)
    n="${1:?usage: ./fc.sh scale-processor N}"
    require_positive_int "$n" "replica count"
    # Proves the §6.3 claim: replicas share one durable consumer, so scaling
    # out must not duplicate rows or corrupt trips.
    dc up -d --no-recreate --scale processor="$n" processor
    echo "Running $n processor replicas off one durable consumer."
    ;;

  fault)
    kind="${1:?usage: ./fc.sh fault none|overheat|weak_battery|dtc|flatline}"
    # model.py matches on these exact names. `./fc.sh fault overheating` used to
    # be accepted, making settings.fault != "none" true -- so the sim logged
    # "injecting fault" and set fault_active while _apply_fault, _update_coolant
    # and voltage all matched on exact names and did nothing. §P4's exit
    # criterion is "every alert kind fires on an injected fault"; this is the
    # failure mode that sends you debugging the alert rules instead of the
    # spelling. SIM_FAULT is also a pydantic Literal now, so a direct
    # `docker compose` run fails at startup naming the field.
    case "$kind" in
      none|overheat|weak_battery|dtc|flatline) ;;
      *) die "unknown fault '$kind'; expected none|overheat|weak_battery|dtc|flatline" ;;
    esac
    # --force-recreate recreates the service at its declared
    # deploy.replicas: ${SIM_COUNT:-3}, discarding any --scale from
    # `./fc.sh scale`. `./fc.sh scale 50 && ./fc.sh fault overheat` therefore
    # dropped the fleet from 50 to 3 -- the exact sequence a "50 cars, one
    # overheating" demo uses -- with nothing reporting it. Carry the running
    # count through instead.
    current="$(running_sim_count)"
    SIM_FAULT="$kind" dc up -d --force-recreate \
        --scale vehicle-sim="$current" vehicle-sim
    echo "$current sims restarted with fault=$kind. Alerts appear ~60s in (SIM_FAULT_AFTER_SECONDS)."
    ;;

  psql)
    # A TTY only when dropping into the shell. `docker compose exec` allocates
    # one by default, so `./fc.sh psql -c "SELECT ..."` -- the invocation
    # README.md:72 documents -- failed with "the input device is not a TTY" in
    # any pipeline, script, CI run or fleetctl.py call. The identical bug was
    # found and fixed for k8s-psql below; this branch never got the treatment.
    #
    # The password comes from the container's own environment rather than
    # `dc exec -e PGPASSWORD=...`, which put it in the docker compose process's
    # argv where `ps aux` and the shell history can read it. k8s-verify already
    # states that policy for itself.
    if [[ $# -eq 0 ]]; then
        dc exec timescaledb sh -c \
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
    else
        dc exec -T timescaledb sh -c \
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' \
            sh "$@"
    fi
    ;;

  verify)
    # The Stage 0 exit criterion, asserted rather than eyeballed. Exits non-zero
    # naming the check that failed, so this is usable in CI and from
    # fleetctl.py. The table stays as context.
    echo "Checking the Stage 0 exit criterion..."
    dc exec -T timescaledb sh -c \
      'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
      <<<"$EXIT_CRITERION_TABLE_SQL"
    echo
    # The running fleet, not the declared one — see running_sim_count().
    expected="$(running_sim_count)"
    row="$(dc exec -T timescaledb sh -c \
      'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -tAq -c "$1"' \
      sh "$EXIT_CRITERION_SQL")"
    if ! assert_exit_criterion "$row" "$expected"; then
        echo >&2
        echo "Logs:  ./fc.sh logs processor   /   ./fc.sh logs vehicle-sim" >&2
        exit 1
    fi
    echo "Then open http://localhost:${WEB_UI_PORT:-8088}/ for the fleet grid, or"
    echo "http://localhost:${GRAFANA_PORT:-3000}/grafana/d/fc-fleet-overview to see it on a panel."
    ;;

  certs)
    bash "$ROOT/tools/certs/make-ca.sh" "${1:-${SIM_COUNT:-3}}"
    ;;

  test)
    # Nothing in the repo used to install this command's dependencies -- no
    # pyproject.toml, no requirements-dev.txt -- so README.md:65's documented
    # command failed on a fresh clone with "No module named 'fc_common'", and
    # the answer lived only in .github/workflows/ci.yml. Advise rather than
    # install: a task runner that silently mutates the active interpreter is
    # worse than one that tells you what to run.
    if ! python -c "import fc_common" >/dev/null 2>&1; then
        echo "The test suite needs its dependencies installed first:" >&2
        echo >&2
        echo "    python -m pip install -r requirements-dev.txt" >&2
        echo >&2
        echo "(ideally in a virtualenv; see requirements-dev.txt for what and why)" >&2
        exit 2
    fi
    python -m pytest tests/ -v "$@"
    ;;

  # ------------------------------------------------------- kubernetes --
  k8s-cluster)
    kind create cluster --name "$KIND_CLUSTER" --config "$ROOT/deploy/kind/cluster.yaml"
    ;;

  k8s-deps)
    echo "==> cert-manager $CERT_MANAGER_VERSION"
    kubectl apply -f "https://github.com/cert-manager/cert-manager/releases/download/$CERT_MANAGER_VERSION/cert-manager.yaml"
    kubectl -n cert-manager wait --for=condition=Available deploy --all --timeout=300s

    # The answer to "a StatefulSet has one pod template, so how does pod n get
    # certificate n?" — issues a per-pod cert at mount time with the CN
    # templated from pod metadata. Helm-only; there is no static manifest.
    echo "==> cert-manager-csi-driver"
    # --force-update: without it, `helm repo add` exits non-zero when the repo
    # already exists pointing at a different URL, and set -e aborts the whole
    # subcommand. k8s-deps promises to be re-runnable.
    helm repo add --force-update jetstack https://charts.jetstack.io >/dev/null
    helm repo update jetstack >/dev/null
    helm upgrade --install cert-manager-csi-driver jetstack/cert-manager-csi-driver \
        --namespace cert-manager --wait

    echo "==> KEDA $KEDA_VERSION"
    kubectl apply --server-side -f "https://github.com/kedacore/keda/releases/download/v$KEDA_VERSION/keda-$KEDA_VERSION.yaml"
    # k8s-up runs k8s-apply straight after this, and the overlay contains a
    # ScaledObject. Without the wait, the apply can land before the CRD is
    # Established and fails with "no matches for kind ScaledObject" -- which
    # reads like a manifest bug rather than a race. cert-manager above already
    # gets this treatment, so the pattern was known.
    kubectl wait --for=condition=Established \
        crd/scaledobjects.keda.sh --timeout=120s
    kubectl -n keda wait --for=condition=Available deploy --all --timeout=300s

    if [[ "$K8S_OVERLAY" == "kind" ]]; then
        # RKE2 ships metrics-server already; kind does not, and without it the
        # ingest HPA reports <unknown> for CPU and never scales.
        echo "==> metrics-server $METRICS_SERVER_VERSION"
        kubectl apply -f "https://github.com/kubernetes-sigs/metrics-server/releases/download/$METRICS_SERVER_VERSION/components.yaml"
        # kind's kubelet serving certs are self-signed, so the default
        # verification fails and every metric stays unavailable.
        #
        # A strategic-merge patch setting the whole args array, not a JSON-Patch
        # `add` to /args/-: the latter appended --kubelet-insecure-tls again on
        # every run, so the arg list grew unbounded and k8s-deps was not
        # re-runnable. Primitive lists are replaced wholesale by strategic
        # merge, which makes this idempotent. The flags below are
        # metrics-server $METRICS_SERVER_VERSION's own defaults plus ours --
        # re-check them when bumping that version.
        kubectl -n kube-system patch deploy metrics-server --type=strategic \
            -p='{"spec":{"template":{"spec":{"containers":[{"name":"metrics-server","args":[
                "--cert-dir=/tmp",
                "--secure-port=10250",
                "--kubelet-preferred-address-types=InternalIP,ExternalIP,Hostname",
                "--kubelet-use-node-status-port",
                "--metric-resolution=15s",
                "--kubelet-insecure-tls"]}]}}}}'
        # The wait goes *after* the patch, not before it. metrics-server
        # v0.7.2's /readyz includes a metric-storage check that cannot pass
        # until a scrape has succeeded, and on kind no scrape succeeds until
        # --kubelet-insecure-tls is set -- so waiting first burned the full
        # timeout and then aborted k8s-deps under `set -e` *before* applying the
        # patch that would have fixed it, on the first run and every re-run.
        # The `kubectl apply` above already guarantees the Deployment object
        # exists, which is all the patch needs.
        kubectl -n kube-system rollout status deploy/metrics-server --timeout=180s

        echo "==> ingress-nginx $INGRESS_NGINX_VERSION"
        kubectl apply -f "https://raw.githubusercontent.com/kubernetes/ingress-nginx/$INGRESS_NGINX_VERSION/deploy/static/provider/kind/deploy.yaml"
        # Move it to the NodePort the PDF specifies, so the browser reaches it
        # the same way here as through the FABRIC bastion tunnel. https lands on
        # 30444 rather than 30443 because ingest already owns that one — and a
        # NodePort collision fails in a way that reads like a cluster problem.
        kubectl -n ingress-nginx patch svc ingress-nginx-controller --type=merge -p '{"spec":{"type":"NodePort","ports":[
            {"name":"http","port":80,"targetPort":"http","nodePort":30080,"protocol":"TCP"},
            {"name":"https","port":443,"targetPort":"https","nodePort":30444,"protocol":"TCP"}]}}'
    else
        # Skipping ingress-nginx here is only correct because the RKE2 server
        # was told to deploy it. RKE2 v1.36 defaults to **traefik** and writes
        # rke2-ingress-nginx.yaml as a "# disabled by configuration" stub, so
        # out of the box the cluster has one IngressClass named `traefik` and
        # none named `nginx`. deploy/fabric/fleetctl.py therefore sets
        #   ingress-controller: [ingress-nginx]
        # in the server config. If that ever stops happening, nothing here
        # fails: the Grafana Ingress is created, no controller claims it
        # because no class matches, and 30080 serves nothing with no error
        # anywhere. Check `kubectl get ingressclass` before debugging Grafana.
        #
        # That setting only works on RKE2 v1.36.x. The pin that holds it there
        # is `Config.rke2_version` in deploy/fabric/fleetctl.py, currently
        # v1.36.7+rke2r1, and the companion manifest that depends on the same
        # pin is deploy/k8s/overlays/fabric/ingress-nginx-nodeport.yaml. On
        # v1.37+ the setting is fatal rather than ignored: rke2-server exits 1
        # on every start with the `ingress-nginx is no longer supported as a
        # standalone ingress controller` fatal and systemd restart-loops it.
        #
        # Keep the two failures apart, because they are opposites and this
        # script can only ever witness the first:
        #   - wrong-but-accepted setting on v1.36 -> SILENT. No `nginx`
        #     IngressClass, no error anywhere, 30080 serves nothing. That is
        #     the failure the paragraph above describes.
        #   - unsupported setting on v1.37+ -> LOUD, but it happens during
        #     `fleetctl.py up` at the `systemctl enable --now rke2-server`
        #     call, never here. There is no cluster at all, so nothing in this
        #     branch runs.
        #
        # local-path is NOT an RKE2 component. It ships with k3s; RKE2 ships no
        # storage provisioner at all, so `kubectl get sc` returns nothing and
        # every PVC the overlay declares -- nats, timescaledb, pg-backup --
        # sits Pending with "pod has unbound immediate PersistentVolumeClaims".
        # The pods that depend on them then fail for reasons that look
        # unrelated: ingest-api crash-loops on a NATS connection timeout.
        echo "==> local-path-provisioner $LOCAL_PATH_VERSION (RKE2 ships no storage class)"
        kubectl apply -f "https://raw.githubusercontent.com/rancher/local-path-provisioner/$LOCAL_PATH_VERSION/deploy/local-path-storage.yaml"
        kubectl -n local-path-storage wait --for=condition=Available deploy/local-path-provisioner --timeout=180s

        # metrics-server genuinely is an RKE2 component.
        echo "==> RKE2 ships metrics-server and (when asked) ingress-nginx; skipping those"
        echo "    (ingress-nginx needs ingress-controller: [ingress-nginx] on the"
        echo "     server -- fleetctl.py sets it; verify with: kubectl get ingressclass)"
        echo "    (it is moved to NodePort 30080 by fleetctl.py, not k8s-apply,"
        echo "     which refuses the fabric overlay)"
    fi
    echo
    echo "Dependencies installed. Next: ./fc.sh k8s-build && ./fc.sh k8s-apply"
    ;;

  k8s-build)
    for svc in $SERVICES; do
        echo "==> $svc"
        docker build -t "$IMAGE_PREFIX/$svc:$IMAGE_TAG" \
            -f "$ROOT/services/$svc/Dockerfile" "$ROOT"
    done
    ;;

  k8s-load)
    # Side-load rather than push. The manifests keep the ghcr.io path in both
    # environments, and the `dev` tag means Kubernetes defaults imagePullPolicy
    # to IfNotPresent, so the node uses what is already there.
    for svc in $SERVICES; do
        kind load docker-image --name "$KIND_CLUSTER" "$IMAGE_PREFIX/$svc:$IMAGE_TAG"
    done
    ;;

  k8s-push)
    # The FABRIC counterpart of k8s-load. kind nodes can be side-loaded; FABRIC
    # VMs cannot, so they pull from GHCR and the images have to actually be
    # there. Nothing in this repository published them before this target
    # existed: CI pushes only on main and tags, and `dev` was never one of the
    # tags it emits, so a fresh slice ImagePullBackOff'd on all five workloads.
    #
    # The tag is sha-<full-sha>, not $IMAGE_TAG. Two reasons: it is what
    # docker/metadata-action emits for type=sha,format=long, so a local push and
    # a CI push of the same commit land on the same name; and $IMAGE_TAG
    # defaults to `dev`, which is the exact value that caused the bug. Pass one
    # explicitly to override:  ./fc.sh k8s-push latest
    push_tag="${1:-}"
    if [[ -z "$push_tag" ]]; then
        if ! push_sha="$(git rev-parse HEAD 2>/dev/null)"; then
            echo "Not a git repository, so there is no sha to tag with." >&2
            echo "Pass a tag explicitly:  ./fc.sh k8s-push <tag>" >&2
            exit 1
        fi
        push_tag="sha-$push_sha"
    fi

    # Uncommitted changes mean the sha names a tree that is not what is being
    # built, so the tag would lie about what is running — which is the whole
    # point of pinning to a sha. A warning, not an error: pushing a dirty tree
    # to your own registry while iterating is reasonable.
    if [[ -n "$(git status --porcelain 2>/dev/null)" ]]; then
        echo "WARNING: the working tree is dirty, so $push_tag does not" >&2
        echo "         describe what is in these images." >&2
        echo >&2
    fi

    # Fail here rather than four minutes into the first push. `docker push` on
    # an unauthenticated daemon reports "denied: ... insufficient_scope", which
    # reads like a permissions problem on the package rather than a missing
    # login.
    if ! docker version --format '{{.Server.Version}}' >/dev/null 2>&1; then
        echo "The Docker daemon is not reachable." >&2
        exit 1
    fi
    echo "==> pushing to $IMAGE_PREFIX at tag $push_tag"
    echo "    If this is the first push, log in first:"
    echo "      echo \$GHCR_TOKEN | docker login ghcr.io -u <github-user> --password-stdin"
    echo "    The token needs write:packages."
    echo

    for svc in $SERVICES; do
        echo "==> $svc"
        docker build -t "$IMAGE_PREFIX/$svc:$push_tag" \
            -f "$ROOT/services/$svc/Dockerfile" "$ROOT"
        docker push "$IMAGE_PREFIX/$svc:$push_tag"
    done

    echo
    echo "Pushed $push_tag. Deploy it with:"
    echo "  python deploy/fabric/fleetctl.py up --only app --image-tag $push_tag"
    echo
    echo "FIRST PUSH ONLY — a brand-new GHCR package is PRIVATE by default, and"
    echo "the FABRIC nodes pull anonymously. Until you change this, every pod"
    echo "stays ImagePullBackOff with a 401 that reads like a bad tag:"
    echo
    for svc in $SERVICES; do
        echo "  https://github.com/users/\${GITHUB_USER:-ryanfio15}/packages/container/fleetcontroller%2F$svc/settings"
    done
    echo
    echo "  -> Danger Zone -> Change visibility -> Public.  Once per package."
    echo "  Verify:  docker manifest inspect $IMAGE_PREFIX/ingest-api:$push_tag"
    ;;

  k8s-apply)
    if [[ "$K8S_OVERLAY" == "fabric" ]]; then
        # The fabric overlay carries EDGE1_ADDR and NODE_CIDR placeholders that
        # only the live slice can fill in. Applying it from here would either
        # fail on an invalid IP or -- worse, if someone had hand-edited stale
        # values in -- deploy a cluster whose server certificate does not cover
        # the address its devices dial. fleetctl.py reads both back from the
        # slice, so it is the only thing that should apply this overlay.
        echo "The fabric overlay is applied by deploy/fabric/fleetctl.py, which" >&2
        echo "substitutes the slice's real addresses:" >&2
        echo >&2
        echo "    python deploy/fabric/fleetctl.py up --only app" >&2
        echo >&2
        echo "Read-only commands (k8s-status, k8s-verify, k8s-psql, k8s-logs," >&2
        echo "k8s-scale) work against FABRIC with KUBECONFIG set." >&2
        exit 2
    fi
    # Refuse the apply when the current kubectl context is not a kind context,
    # BEFORE anything mutates the cluster. This is the layer that was missing
    # when the kind overlay was applied to the live FABRIC cluster and the
    # apply reported success: `:dev` tags everywhere, a kustomize-hashed
    # fleet-db-<hash> Secret only the kind overlay's secretGenerator can
    # produce, every nodeSelector gone because the kind overlay has no
    # placement.yaml, processor on the cp-1 control-plane node, and `FATAL:
    # password authentication failed for user "fleet_writer"` for 22 hours with
    # 119k messages backed up in JetStream. See the full account on
    # assert_kube_context above.
    #
    # PLACEMENT IS LOAD-BEARING, three ways:
    #   - AFTER the fabric refusal above, so the fabric overlay keeps exiting 2
    #     with its own message about fleetctl.py and never reaches a check that
    #     is specific to kind. assert_kube_context returns 0 for any overlay
    #     that is not `kind`, so this is belt and braces rather than the only
    #     thing keeping fabric out.
    #   - BEFORE the secret.env check below. A complete secret.env is
    #     irrelevant if the target cluster is the wrong one, and the wrong
    #     cluster is the more expensive of the two mistakes, so it is reported
    #     first rather than behind a file-contents complaint.
    #   - Above all BEFORE `k delete job migrate` below, the arm's first
    #     mutating command. A guard that ran after it would already have
    #     deleted the migrate Job on the wrong cluster, which is precisely the
    #     damage it exists to prevent.
    #
    # k8s-up reaches this through `"$0" k8s-apply` near the end of this file,
    # so the whole k8s-up sequence's apply step is covered without a second
    # copy of the guard there.
    #
    # exit 2 for the same reason as the secret.env guard below and the `up`
    # arm: a wrong kubectl context is a precondition failure, which is die()'s
    # code. exit 1 is reserved for a failed assertion about a running stack
    # (verify and k8s-verify).
    if ! assert_kube_context "$K8S_OVERLAY"; then
        # Nothing further printed on purpose: assert_kube_context has already
        # named the context, the overlay, both remedies and the override.
        exit 2
    fi
    # Refuse the apply on a secret.env that is short of a key, BEFORE anything
    # mutates the cluster. This is the layer that was missing when all three
    # role passwords went absent and every layer still reported success:
    # migrate-job.yaml marks the three password secretKeyRefs `optional: true`,
    # db/migrate.sh USED TO skip an unsupplied password and exit 0 so the Job
    # reported `Completed` (it now fails on that condition instead -- see the
    # role-passwords section of db/migrate.sh), and the three consumers
    # reference the SAME keys as REQUIRED
    # secretKeyRefs -- so fleet-api x2, grafana and processor (four pods) all
    # sat in CreateContainerConfigError with "couldn't find key
    # FLEET_WRITER_PASSWORD in Secret fleet/fleet-db-<hash>" while JetStream lag
    # climbed to 459/500 because the processor never started. See the full
    # account on assert_env_keys above.
    #
    # PLACEMENT IS LOAD-BEARING, two ways:
    #   - AFTER the fabric refusal above, so the fabric overlay keeps exiting 2
    #     with its own message and never reaches a check that does not apply to
    #     it. The fabric overlay seals its keys with kubeseal and has no plain
    #     secret.env to read, so it is deliberately NOT covered here; the
    #     equivalent check would belong in deploy/fabric/fleetctl.py, which this
    #     change does not touch.
    #   - BEFORE `k delete job migrate` below, which mutates the cluster. A
    #     guard that ran after it would already have destroyed the Job while
    #     refusing to replace it.
    #
    # k8s-up reaches this through `"$0" k8s-apply`, so the guard covers the
    # whole k8s-up sequence's apply step without needing its own copy there.
    #
    # DELIBERATELY NOT GUARDED: k8s-diff, k8s-build, k8s-load and k8s-push.
    # None of them reads secret.env or mutates the cluster's Secret, and a
    # guard on a read-only or image-only target would fail the very `k8s-diff`
    # an operator ran to find out what is wrong. k8s-apply is the single point
    # at which a short secret.env becomes a broken cluster, so it is the single
    # point that needs the check.
    #
    # Six keys here against five in the `up` arm: FLEET_API_PASSWORD is
    # required on the cluster because deploy/k8s/base/fleet-api.yaml:128
    # connects as `fleet_api`, while Compose connects as the superuser. See the
    # `up` arm for the full note.
    #
    # exit 2 for the same reason as the `up` arm: a short env file is a
    # precondition failure, which is die()'s code, not a failed assertion about
    # a running stack (exit 1, used by k8s-verify).
    if ! assert_env_keys "$ROOT/deploy/k8s/overlays/$K8S_OVERLAY/secret.env" \
         POSTGRES_USER POSTGRES_PASSWORD POSTGRES_DB \
         FLEET_WRITER_PASSWORD FLEET_API_PASSWORD GRAFANA_RO_PASSWORD; then
        # Nothing further printed on purpose: assert_env_keys has already named
        # every missing key, the file, its .example and the consequence.
        exit 2
    fi
    # A Job's spec is immutable. Once a migration is added the generated
    # ConfigMap's name hash moves, the Job's volume reference changes, and the
    # apply fails with "field is immutable" — so the Job goes first.
    k delete job migrate --ignore-not-found
    # The Ingress moved out of grafana.yaml and was renamed grafana -> fleet
    # when it grew the /api and / routes. kubectl prunes nothing, so on a
    # cluster that ran the older manifests both exist at apply time -- and
    # ingress-nginx's admission webhook rejects the *whole apply* over the
    # duplicated /grafana path rather than tolerating it. Not tidying.
    k delete ingress grafana --ignore-not-found
    kz | kubectl apply -f -
    echo
    echo "Applied overlay '$K8S_OVERLAY'. Watch it come up with:"
    echo "  ./fc.sh k8s-status"
    echo
    echo "  Web UI     http://localhost:30080/"
    echo "  Grafana    http://localhost:30080/grafana"
    ;;

  k8s-diff)
    kz | kubectl diff -f - || true
    ;;

  k8s-status)
    k get pods -o wide
    echo
    k get hpa,scaledobject 2>/dev/null || true
    echo
    # Pods stuck Pending with a cert volume almost always means the issuer is
    # not Ready, so it is worth seeing both together.
    k get certificate,issuer 2>/dev/null || true
    ;;

  k8s-verify)
    # The same assertions as `./fc.sh verify`, run against the cluster, from the
    # same two shared constants so the two cannot drift. The password is read
    # from the container's own environment rather than pulled out of the Secret,
    # so nothing sensitive lands in a shell history.
    echo "Checking the Stage 0 exit criterion on the cluster..."
    k exec -i statefulset/timescaledb -c timescaledb -- sh -c \
      'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1' \
      <<<"$EXIT_CRITERION_TABLE_SQL"
    echo
    # The fleet size here is the StatefulSet's, not SIM_COUNT: the overlay
    # declares replicas and `k8s-scale` moves them, so asking the cluster is the
    # only answer that stays true. SIM_COUNT is the fallback for the case where
    # the StatefulSet is missing entirely, which fails the check anyway.
    expected="$(k get statefulset/sim-car -o jsonpath='{.spec.replicas}' 2>/dev/null || true)"
    [[ "$expected" =~ ^[0-9]+$ ]] || expected="${SIM_COUNT:-3}"
    row="$(k exec -i statefulset/timescaledb -c timescaledb -- sh -c \
      'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" -v ON_ERROR_STOP=1 -tAq -c "$1"' \
      sh "$EXIT_CRITERION_SQL")"
    if ! assert_exit_criterion "$row" "$expected"; then
        echo >&2
        echo "Logs:  ./fc.sh k8s-logs processor   /   ./fc.sh k8s-logs sim-car" >&2
        exit 1
    fi
    echo "Then open http://localhost:30080/            (the fleet grid)"
    echo "     and  http://localhost:30080/grafana/d/fc-fleet-overview"
    ;;

  k8s-scale)
    n="${1:?usage: ./fc.sh k8s-scale N}"
    # Bounded for the same reason `scale` is: k8s-scale had no upper bound at
    # all, so `./fc.sh k8s-scale 60` produced sim-car-50+ -- ids the 003 seed
    # does not contain. ingest answers 202, the processor then fails the foreign
    # key on every batch, and those vehicles' data is lost silently.
    require_fleet_size "$n"
    # Still one number. Pod names are the vehicle IDs, so this adds sim-car-3,
    # sim-car-4, ... each with its own certificate.
    #
    # Imperative, and therefore temporary: the overlay declares replicas, so the
    # next k8s-apply scales the fleet straight back to that number. For a fleet
    # size that survives an apply, edit `replicas` in the overlay instead —
    # which is where "the fleet grows by changing one number" actually lives.
    k scale statefulset/sim-car --replicas="$n"
    echo "Running $n simulated vehicles (until the next k8s-apply)."
    ;;

  k8s-psql)
    # A TTY only when dropping into the shell. `k8s-psql -c "SELECT ..."` is
    # non-interactive, and asking for a TTY there fails with "Unable to use a
    # TTY" instead of running the query.
    if [[ $# -eq 0 ]]; then
        k exec -it statefulset/timescaledb -c timescaledb -- sh -c \
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB"'
    else
        k exec -i statefulset/timescaledb -c timescaledb -- sh -c \
            'PGPASSWORD="$POSTGRES_PASSWORD" psql -U "$POSTGRES_USER" -d "$POSTGRES_DB" "$@"' \
            sh "$@"
    fi
    ;;

  k8s-logs)
    svc="${1:?usage: ./fc.sh k8s-logs ingest|processor|sim-car|timescaledb|nats|grafana}"
    k logs -l "app.kubernetes.io/name=$svc" --all-containers --tail=100 -f
    ;;

  k8s-up)
    "$0" k8s-cluster
    "$0" k8s-deps
    "$0" k8s-build
    "$0" k8s-load
    "$0" k8s-apply
    ;;

  k8s-down)
    kind delete cluster --name "$KIND_CLUSTER"
    ;;

  help) show_help ;;

  # Split from `help` deliberately. These used to share an arm, so the case fell
  # off the end and `./fc.sh nuk`, `k8s-aply` and `verfiy` all exited **0**.
  # Everything here delegates to everything else -- the Makefile, k8s-up,
  # fleetctl.py -- so a typo became a silent no-op that read as a pass: the same
  # failure shape as a `verify` that never compared anything.
  *)
    show_help >&2
    echo >&2
    die "unknown command: $cmd"
    ;;
esac
