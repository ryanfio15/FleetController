#!/usr/bin/env bash
# Local development CA for FleetController.
#
# Produces the same chain shape cert-manager will issue in Stage 2, so the
# Envoy config and the client code do not change between environments:
#
#   fc-root-ca            self-signed root
#   ├── ingest-server     server cert, SAN: ingest, localhost, 127.0.0.1
#   └── sim-car-N         one client cert per vehicle, CN == vehicle_id
#
# The CN is load-bearing: ingest takes the vehicle_id from it and from nowhere
# else (docs/TECHNICAL_PLAN.md §6.1).
#
#   ./tools/certs/make-ca.sh [vehicle_count]
#
# Output lands in tools/certs/out/, which is gitignored. Never commit a key.
set -euo pipefail

# Git Bash / MSYS on Windows rewrites arguments that look like absolute paths,
# turning "/O=FleetController/CN=sim-car-0" into "C:/Program Files/Git/O=...".
# Harmless to export on Linux and macOS.
export MSYS_NO_PATHCONV=1
export MSYS2_ARG_CONV_EXCL='*'

# Every file this script writes is born 0600, rather than being written at the
# prevailing umask (normally 0644) and tightened by the `chmod 600 ./*.key` at
# the end. Under `set -e` any openssl failure in the leaf loop aborted the
# script before that chmod ran and left every key written so far permanently
# world-readable -- including the root CA private key.
#
# The final chmod stays as belt and braces. Note that on NTFS -- and fc.sh's own
# header establishes Windows as the primary dev platform -- both are close to
# cosmetic: the POSIX mode bits Git Bash reports are not the ACL the filesystem
# enforces. Treat tools/certs/out/ as readable by your user account and do not
# rely on these numbers for secrecy.
umask 077

# `${1-3}`, not `${1:-3}`. With the colon, bash substitutes the default for a
# value that is empty *as well as* unset, so an explicitly empty argument
# silently became 3 -- which is how a loop testing this very guard with `""`
# reached openssl and reissued the local CA's leaf certificates. Without the
# colon, an *absent* argument still defaults to 3 and an *empty* one fails the
# regex below. One character, and "" stops meaning "default".
COUNT="${1-3}"
# `make-ca.sh abc` used to evaluate $((COUNT - 1)) with COUNT=abc -- bash treats
# an unset name as 0 -- so `seq 0 -1` emitted nothing, **zero client certs were
# issued**, the script exited 0 and the summary cheerfully claimed "Wrote 1 leaf
# certs". `make-ca.sh 0` did the same. Since plan §16 step 1 opens P2 with
# `./fc.sh certs 3`, a silent zero-cert run there sends you debugging Envoy
# instead of your typo. (Bash arithmetic also evaluates array subscripts, so an
# unvalidated COUNT is an injection vector; same one-line fix.)
if [[ ! "$COUNT" =~ ^[1-9][0-9]*$ ]]; then
    echo "vehicle_count must be a positive integer, got '$COUNT'" >&2
    echo "usage: ./tools/certs/make-ca.sh [vehicle_count]" >&2
    exit 2
fi

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
OUT="$HERE/out"
DAYS_CA=3650
# 24-hour leaf certs. Short lifetimes are what let us skip CRL/OCSP entirely
# and force the renewal path to exist from the start (§7.2).
DAYS_LEAF=1

# NOTE: every validation above this line is load-bearing for safety, not just
# for ergonomics. The regex is the last thing that runs before the first
# filesystem write, so a rejected argument cannot create, overwrite or read
# anything — which is what makes the guard testable without issuing
# certificates (tests/unit/test_make_ca.py pins both the rejection and this
# ordering). Do not move a check below this point.
mkdir -p "$OUT"
# 0755, explicitly, because `umask 077` above would otherwise create out/ as
# 0700 and make the 0644 on the public certificates unreachable *through the
# directory*: the uid 10001 / uid 101 containers that plan §16 steps 2-4
# bind-mount ca.crt and the leaf certs into do not run as the user who ran this
# script, and a traversable directory is the half of that permission that is
# easy to forget. Keys stay 0600 inside it, which is the part that matters.
chmod 755 "$OUT"
cd "$OUT"

log() { printf '  %s\n' "$*"; }

# ------------------------------------------------------------------- root CA
if [[ -f ca.key && -f ca.crt ]]; then
    log "root CA exists, reusing"
else
    log "creating root CA"
    openssl genrsa -out ca.key 4096
    openssl req -x509 -new -nodes -key ca.key -sha256 -days "$DAYS_CA" \
        -subj "/O=FleetController/CN=fc-root-ca" -out ca.crt
fi

# --------------------------------------------------------------- server cert
log "issuing ingest server cert"
openssl genrsa -out ingest-server.key 2048
openssl req -new -key ingest-server.key \
    -subj "/O=FleetController/CN=ingest" -out ingest-server.csr

cat > ingest-server.ext <<'EXT'
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = serverAuth
subjectAltName = DNS:ingest, DNS:localhost, DNS:ingest.fleet.svc.cluster.local, IP:127.0.0.1
EXT

openssl x509 -req -in ingest-server.csr -CA ca.crt -CAkey ca.key -CAcreateserial \
    -out ingest-server.crt -days "$DAYS_LEAF" -sha256 \
    -extfile ingest-server.ext

# -------------------------------------------------------------- client certs
cat > client.ext <<'EXT'
basicConstraints = CA:FALSE
keyUsage = critical, digitalSignature, keyEncipherment
extendedKeyUsage = clientAuth
EXT

# 0-based and unpadded, because the CN has to equal the StatefulSet pod name
# that cert-manager-csi-driver templates in Kubernetes: pod name == hostname ==
# CN == vehicle_id, with no translation step anywhere.
for i in $(seq 0 $((COUNT - 1))); do
    id="sim-car-$i"
    log "issuing client cert $id"

    openssl genrsa -out "$id.key" 2048
    # CN carries the vehicle_id. Everything downstream depends on this.
    openssl req -new -key "$id.key" \
        -subj "/O=FleetController/OU=vehicles/CN=$id" -out "$id.csr"
    openssl x509 -req -in "$id.csr" -CA ca.crt -CAkey ca.key -CAcreateserial \
        -out "$id.crt" -days "$DAYS_LEAF" -sha256 -extfile client.ext

    # The fingerprint ingest checks against its revocation denylist.
    openssl x509 -in "$id.crt" -noout -fingerprint -sha256 \
        | sed 's/.*=//; s/://g' | tr 'A-Z' 'a-z' > "$id.fingerprint"
done

rm -f ./*.csr ./*.ext

# Belt and braces on top of the umask, and the one place the public/private
# split is stated explicitly. Certificates and fingerprints are published
# artefacts: 0600 on them would block the bind mounts plan §16 steps 2-4 add
# for Envoy and the sims, which run as uid 10001 and not as you. Keys stay 0600.
chmod 600 ./*.key
chmod 644 ./*.crt ./*.fingerprint

echo
echo "Wrote $((COUNT + 1)) leaf certs to tools/certs/out/ ($COUNT client + 1 server)"
echo "Verify one with:"
echo "  openssl verify -CAfile tools/certs/out/ca.crt tools/certs/out/sim-car-0.crt"
echo "  openssl x509 -in tools/certs/out/sim-car-0.crt -noout -subject"
