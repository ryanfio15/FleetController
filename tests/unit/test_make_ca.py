"""`make-ca.sh`'s argument guard, tested without issuing a certificate.

This file is the direct consequence of a guardrail breach: a loop written to
exercise this guard passed `""` among its bad arguments, and `COUNT="${1:-3}"`
substituted the default for an *empty* value as well as an unset one — so the
empty case sailed past the guard, reached `openssl`, and reissued the local CA's
leaf certificates. The lesson was not "be careful with `:-`". It was that
**exercising a destructive path to test the guard meant to prevent it is a wager
on the code under test.**

So the design here is safe by construction, not by trust:

* the script is copied into `tmp_path` first. `HERE` is derived from
  `BASH_SOURCE`, so `OUT="$HERE/out"` resolves inside the copy — even a
  completely broken guard could only write to `tmp_path/out`, never to
  `tools/certs/out/`;
* only arguments the regex **rejects** are ever passed. Never one it accepts;
* and one test pins the ordering that makes the above true, so a later edit
  cannot quietly move the check below the first `mkdir` and turn this file
  destructive.
"""

import re
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
MAKE_CA = ROOT / "tools" / "certs" / "make-ca.sh"

BASH = shutil.which("bash")
pytestmark = pytest.mark.skipif(BASH is None, reason="bash is not on PATH")

# Every one of these fails `^[1-9][0-9]*$`. Nothing here may be a value the
# guard accepts: a passing argument would issue certificates.
REJECTED = ["abc", "0", "-1", "3.5", "", "2x", "1e3", "+4", " ", "9999999999999999999999x"]


@pytest.fixture
def script(tmp_path):
    """An isolated copy, so `OUT` can only ever resolve inside tmp_path."""
    here = tmp_path / "certs"
    here.mkdir()
    copy = here / "make-ca.sh"
    shutil.copy(MAKE_CA, copy)
    return copy


def run(script, *args):
    return subprocess.run(
        [BASH, str(script), *args],
        cwd=script.parent,
        capture_output=True,
        text=True,
        timeout=60,
    )


@pytest.mark.parametrize("bad", REJECTED)
def test_a_non_positive_integer_is_refused(script, bad):
    done = run(script, bad)

    assert done.returncode == 2, done.stdout + done.stderr
    assert "must be a positive integer" in done.stderr
    # The guard must refuse *before* doing any work. `make-ca.sh abc` used to
    # evaluate $((COUNT - 1)) with COUNT unset -> 0, so `seq 0 -1` emitted
    # nothing: zero client certs issued, exit 0, and a summary claiming
    # "Wrote 1 leaf certs". Plan §16 step 1 opens P2 with `./fc.sh certs 3`, so
    # a silent zero-cert run there sends you debugging Envoy, not your typo.
    assert not (script.parent / "out").exists()


def test_an_explicitly_empty_argument_is_refused_not_defaulted(script):
    """The exact value that caused the breach.

    `${1:-3}` turned `""` into 3 and issued three vehicles' certificates.
    `${1-3}` leaves it empty, so the regex rejects it. An *absent* argument
    still defaults to 3 — that behaviour is documented and relied on by
    `./fc.sh certs`, and is deliberately not exercised here because exercising
    it means issuing certificates.
    """
    done = run(script, "")

    assert done.returncode == 2
    assert "got ''" in done.stderr
    assert not (script.parent / "out").exists()


def test_the_default_is_colon_less_so_empty_is_not_unset():
    """Asserted on the source, because the accepting path cannot be run."""
    source = MAKE_CA.read_text(encoding="utf-8")
    assert 'COUNT="${1-3}"' in source
    assert 'COUNT="${1:-3}"' not in source


def test_the_guard_precedes_every_side_effect():
    """The property that makes this whole file safe.

    If a later edit moves the regex below `mkdir`/`cd`/`openssl`, the tests
    above start creating directories in tmp_path — and the next person to copy
    the pattern against the real script issues certificates again. Pin the
    ordering rather than relying on having read it once.
    """
    lines = MAKE_CA.read_text(encoding="utf-8").splitlines()

    def first(pattern):
        rx = re.compile(pattern)
        for i, line in enumerate(lines):
            if rx.search(line):
                return i
        raise AssertionError(f"no line matching {pattern!r}")

    guard = first(r'^if \[\[ ! "\$COUNT" =~')
    assert guard < first(r"^mkdir -p"), "the guard must precede the first mkdir"
    assert guard < first(r"^cd "), "the guard must precede the first cd"
    # An invocation, not a comment that mentions openssl.
    assert guard < first(r"^[ \t]*openssl[ \t]"), "the guard must precede openssl"


def test_keys_are_born_private_and_the_directory_stays_traversable():
    """A-316, asserted on the source for the same reason as above.

    `umask 077` is what stops a root CA private key existing at 0644 even for
    an instant; `chmod 755` on the output directory is what stops that umask
    making the *public* certificates unreachable through it for the uid 10001 /
    uid 101 containers plan §16 steps 2-4 mount them into.
    """
    source = MAKE_CA.read_text(encoding="utf-8")
    assert "umask 077" in source
    assert 'chmod 755 "$OUT"' in source
    assert "chmod 600 ./*.key" in source
    assert "chmod 644 ./*.crt ./*.fingerprint" in source
