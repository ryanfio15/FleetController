#!/usr/bin/env python3
"""Provision FleetController on FABRIC, end to end, from this folder.

    python deploy/fabric/fleetctl.py check      validate credentials; create nothing
    python deploy/fabric/fleetctl.py up         slice -> RKE2 -> deps -> app
    python deploy/fabric/fleetctl.py keys        mint/renew the bastion key
    python deploy/fabric/fleetctl.py status      where everything stands
    python deploy/fabric/fleetctl.py kubeconfig  (re-)fetch the kubeconfig
    python deploy/fabric/fleetctl.py tunnel      the SSH tunnels, for a browser
    python deploy/fabric/fleetctl.py renew       extend the slice lease
    python deploy/fabric/fleetctl.py reset       tear RKE2 down, keep the slice
    python deploy/fabric/fleetctl.py destroy     delete the slice

`up` is the whole thing and is safe to re-run: it reuses an existing slice,
skips RKE2 where it is already installed, and re-applies the manifests. Each
stage can also be run on its own with --only, which is what you want when one
step fails and the rest are already done.

Why a script rather than a notebook: slice leases expire, so this gets run more
than once, and the two values the Kubernetes overlay needs — edge-1's address
and the FABNetv4 subnet — are *discovered* here rather than typed in. That
removes the main chance to deploy something that looks healthy and cannot
connect.

                      ---- read this before the first run ----

Nothing in this file has been run against the real testbed. It is written to
fablib's documented API, but FABRIC-side behaviour (site capacity, image names,
how long post-boot config takes) is not something the author could verify. Run
`check` first: it talks to FABRIC read-only, prints what it finds, and creates
nothing. If an API call in here is wrong, that is where it surfaces, for the
price of nothing.
"""

from __future__ import annotations

import argparse
import ipaddress
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import textwrap
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import NoReturn

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]  # repository root
KUBECONFIG = HERE / "kubeconfig"  # gitignored

# FABNetv4's global address space. Nodes need an explicit route to it; without
# one they can reach their own subnet and nothing else on the testbed.
FABNET_V4 = "10.128.0.0/10"

# --------------------------------------------------------------------------- #
# Timeouts
#
# Every subprocess, every node.execute and every kubectl below is bounded. The
# testbed is shared and reached through a bastion, so "hung" and "slow" are not
# distinguishable from the outside -- without these, a dropped tunnel mid-apply
# stalls the run forever with no output. fablib's Node.execute takes a timeout=
# and its own retry/retry_interval apply to the SSH *connection* only, so the
# command itself needs a bound here.
# --------------------------------------------------------------------------- #

PROBE_TIMEOUT = 60  # `systemctl is-active`, `ip -4 -o addr show`, readyz
REMOTE_TIMEOUT = 300  # ordinary remote work: tee, cat, rm -rf
INSTALL_TIMEOUT = 1200  # `curl | sh` and the first rke2 start, over a bastion
LOCAL_TIMEOUT = 120  # icacls, git rev-parse
KUBECTL_TIMEOUT = 300  # wall clock for one kubectl invocation
KUBECTL_REQUEST_TIMEOUT = "60s"  # kubectl's own default is 0 == forever
KUSTOMIZE_TIMEOUT = 120
DEPS_TIMEOUT = 1800  # ./fc.sh k8s-deps pulls and waits on three charts

# Rollout verification (C-002). The wall clock has to exceed the value handed to
# `kubectl rollout status --timeout=`, or the subprocess bound fires first and
# reports a hang where there was a legible timeout.
ROLLOUT_TIMEOUT = "300s"
ROLLOUT_WALL_TIMEOUT = 360


# --------------------------------------------------------------------------- #
# Configuration
#
# Sizing matches docs/TECHNICAL_PLAN.md §10. state-1 is oversized on purpose: a
# 20Gi readings PVC plus 5Gi of JetStream plus WAL plus the pg-backup target,
# and §6.4 shows 20Gi is only about five days of headroom at 50 cars even with
# the retention policies in place.
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class Node:
    name: str
    tier: str  # the nodeSelector label deploy/k8s/overlays/fabric pins to
    cores: int
    ram: int  # GB
    disk: int  # GB


@dataclass
class Config:
    slice_name: str = "fleetcontroller"
    site: str | None = None  # None = let fablib pick one with capacity
    image: str = "default_ubuntu_22"
    network_name: str = "fabnet"
    rke2_version: str = ""  # "" = the installer's stable channel
    # The one copy of the lease length. It is passed to Slice.submit as
    # lease_in_hours and reused by `renew`; --lease-days overrides both. Leaving
    # it unpassed is not "14 days" but FABRIC's own 24-hour default, which
    # reclaims all five VMs overnight.
    lease_days: int = 14
    # The tag the overlay's five images are pulled at. None = derive it from
    # `git rev-parse HEAD`, which is what CI publishes (type=sha,format=long ->
    # sha-<full>). Nothing in this repository has ever published `dev`.
    image_tag: str | None = None
    nodes: list[Node] = field(
        default_factory=lambda: [
            Node("cp-1", "control", 4, 8, 50),
            Node("edge-1", "edge", 2, 4, 20),
            Node("worker-1", "pipeline", 4, 8, 40),
            Node("worker-2", "pipeline", 4, 8, 40),
            # 10GB, not the 16 the plan asks for: a project without the
            # VM.NoLimitRAM tag is capped at 10GB per VM, and the orchestrator
            # rejects the whole slice rather than trimming it. Disk and cores
            # are unaffected -- cloud-edu carries VM.NoLimitDisk and
            # VM.NoLimitCPU, and it is disk that §6.4 sizes state-1 for.
            Node("state-1", "state", 4, 10, 100),
        ]
    )

    @property
    def control(self) -> Node:
        return self.nodes[0]

    @property
    def agents(self) -> list[Node]:
        return self.nodes[1:]

    def total(self) -> tuple[int, int, int]:
        return (
            sum(n.cores for n in self.nodes),
            sum(n.ram for n in self.nodes),
            sum(n.disk for n in self.nodes),
        )


# --------------------------------------------------------------------------- #
# Output helpers
# --------------------------------------------------------------------------- #

_BOLD, _DIM, _RED, _GREEN, _YELLOW, _OFF = (
    ("\033[1m", "\033[2m", "\033[31m", "\033[32m", "\033[33m", "\033[0m")
    if sys.stdout.isatty()
    else ("", "", "", "", "", "")
)


REDACTED = "***redacted***"

# Values that must never reach stdout or stderr, whatever path the message takes
# to get there. The RKE2 node token is the one that matters: it is
# cluster-admin-equivalent -- enough to join an arbitrary node -- and the error
# paths that print a config body or a failed command verbatim are exactly the
# output a user pastes into a bug report. Registered rather than threaded
# through every signature so a new print site cannot reintroduce the leak.
_SECRETS: set[str] = set()

# `token: "..."` in an RKE2 config body. Matched structurally as well as by
# value, so a read-back that returns a *different* token still gets redacted.
_TOKEN_LINE = re.compile(r"^(\s*token\s*:\s*).*$", re.MULTILINE)


def register_secret(value: str) -> None:
    """Scrub `value` from every later message. Short values are ignored."""
    if value and len(value.strip()) >= 8:
        _SECRETS.add(value.strip())


def scrub(text: str) -> str:
    for secret in _SECRETS:
        text = text.replace(secret, REDACTED)
    return text


def redact_config(text: str, extra: str = "") -> str:
    """An RKE2 config body with its join token removed.

    Both halves matter: `extra` covers the token this run generated, and the
    regex covers a token that came back from the node and therefore was never
    registered -- a mangled read-back is the one case this function exists for.
    """
    out = _TOKEN_LINE.sub(rf'\1"{REDACTED}"', text)
    if extra:
        out = out.replace(extra, REDACTED)
    return scrub(out)


def stage(msg: str) -> None:
    print(f"\n{_BOLD}==> {scrub(msg)}{_OFF}", flush=True)


def info(msg: str) -> None:
    print(f"    {scrub(msg)}", flush=True)


def ok(msg: str) -> None:
    print(f"    {_GREEN}ok{_OFF}   {scrub(msg)}", flush=True)


def warn(msg: str) -> None:
    print(f"    {_YELLOW}warn{_OFF} {scrub(msg)}", flush=True)


def die(msg: str, hint: str = "") -> NoReturn:
    print(f"\n{_RED}error{_OFF} {scrub(msg)}", file=sys.stderr)
    if hint:
        print(textwrap.indent(scrub(hint).strip(), "      "), file=sys.stderr)
    raise SystemExit(1)


# --------------------------------------------------------------------------- #
# Local prerequisites
# --------------------------------------------------------------------------- #

# fablib reads these from ~/.fabric_rc or the environment. They are listed here
# so a missing one is reported by name up front, rather than as an opaque
# failure three minutes into a slice submission.
REQUIRED_VARS = [
    ("FABRIC_PROJECT_ID", "your project's GUID, from the FABRIC portal"),
    ("FABRIC_TOKEN_LOCATION", "path to the token JSON downloaded from the portal"),
    ("FABRIC_BASTION_USERNAME", "portal username, e.g. ryanfio15_0000012345"),
    ("FABRIC_BASTION_KEY_LOCATION", "private key registered as your bastion key"),
    ("FABRIC_SLICE_PRIVATE_KEY_FILE", "private half of your sliver keypair"),
    ("FABRIC_SLICE_PUBLIC_KEY_FILE", "public half of your sliver keypair"),
]


def load_fabric_rc() -> None:
    """Source ~/.fabric_rc into the environment if it has not been already.

    fablib picks this file up on its own in a Jupyter kernel, but a plain
    `python fleetctl.py` in a terminal does not, which is the single most
    common reason this works in a notebook and not here.
    """
    rc = Path(os.environ.get("FABRIC_RC", Path.home() / ".fabric_rc"))
    if not rc.is_file():
        return
    for line in rc.read_text().splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        line = line.removeprefix("export ").strip()
        if "=" not in line:
            continue
        key, _, value = line.partition("=")
        os.environ.setdefault(key.strip(), value.strip().strip("'\""))
    info(f"loaded {rc}")


def find_bash() -> str:
    """Absolute path to a POSIX bash. Never the bare name "bash".

    CreateProcess resolves a bare executable name against System32 *before*
    PATH, and Windows ships C:\\Windows\\System32\\bash.exe -- the WSL
    launcher. So subprocess.run(["bash", ...]) does not run the Git Bash on
    PATH; it runs a Linux bash in a different filesystem namespace, with its
    own PATH and no idea what C:\\Users means. The symptoms are all
    misdirection:

      /bin/bash: C:UsersRyan...fc.sh: No such file or directory
      ./.env: line 3: $'\\r': command not found
      fc.sh: line 161: kubectl: command not found

    and check_local passes throughout, because shutil.which walks PATH and
    truthfully reports Git Bash. Resolving the path here makes the check and
    the call agree.
    """
    found = shutil.which("bash")
    if found and "system32" not in found.lower():
        return found

    for candidate in (
        r"C:\Program Files\Git\bin\bash.exe",
        r"C:\Program Files\Git\usr\bin\bash.exe",
        r"C:\Program Files (x86)\Git\bin\bash.exe",
    ):
        if Path(candidate).is_file():
            return candidate

    die(
        "no POSIX bash found (the System32 one is WSL and will not work)",
        "Install Git for Windows, or put its bin directory on PATH ahead of"
        "\nC:\\Windows\\System32. Checked:\n"
        f"  shutil.which('bash') -> {found or '(nothing)'}",
    )


def check_local(require_kubectl: bool = True) -> None:
    load_fabric_rc()

    missing = [(k, why) for k, why in REQUIRED_VARS if not os.environ.get(k)]
    if missing:
        die(
            f"{len(missing)} FABRIC setting(s) not set",
            "\n".join(f"{k:32s} {why}" for k, why in missing)
            + "\n\nPut them in ~/.fabric_rc (the portal generates one for you), or"
            "\nexport them in this shell. See deploy/fabric/README.md.",
        )

    for key in (
        "FABRIC_TOKEN_LOCATION",
        "FABRIC_BASTION_KEY_LOCATION",
        "FABRIC_SLICE_PRIVATE_KEY_FILE",
    ):
        path = Path(os.environ[key]).expanduser()
        if not path.is_file():
            die(f"{key} points at a file that does not exist: {path}")

    if require_kubectl:
        if not shutil.which("kubectl"):
            die("kubectl not found on PATH")
        find_bash()  # dies with a specific message if only WSL's bash exists

    ok("credentials and tooling present")


def ensure_home_env() -> None:
    """Give fablib a HOME, which PowerShell and cmd do not set.

    fablib computes DEFAULT_WORK_DIR = f"{os.environ['HOME']}/work" in the body
    of its Constants class, so a missing HOME is a KeyError raised during
    `import` -- before any fablib call, and with a traceback that points at
    constants.py rather than at the shell. Git Bash sets HOME and Windows sets
    USERPROFILE, which is why this breaks in PowerShell only.

    USERPROFILE is used rather than Path.home() so the work directory resolves
    to the same place in every shell: C:/Users/<you>/work/fabric_config, which
    is where fablib keeps its generated keys and its own ssh_config.
    """
    if os.environ.get("HOME"):
        return
    home = os.environ.get("USERPROFILE") or str(Path.home())
    os.environ["HOME"] = home
    info(f"HOME was unset; using {home} (fablib reads it at import time)")


def patch_windows_tempfile() -> None:
    """Work around an fim bug that only bites on Windows.

    fim serialises every topology it receives -- the advertised resources and
    each slice -- to a NamedTemporaryFile, then re-opens it *by name* to parse
    it (fim/graph/networkx_property_graph.py). With `delete=True`, its default,
    Windows opens the file with FILE_FLAG_DELETE_ON_CLOSE and a share mode that
    refuses the second open, so nx.read_graphml raises PermissionError. POSIX
    allows it, which is why this is invisible on Linux and in JupyterHub.

    fim swallows that with a bare `except: pass` and reports only
    "Unable to read graph <tmp path>", naming a file that no longer exists by
    the time you look. Hence patching here rather than guessing from the
    message: `check` otherwise dies at the site lookup, and `--site` only moves
    the failure to `submit`, which parses the slice topology the same way.

    Python 3.12 has delete_on_close for exactly this, so the file is still
    cleaned up at context exit. On 3.11 it has to be unlinked at exit instead.
    """
    if sys.platform != "win32":
        return

    import atexit
    import tempfile

    original = tempfile.NamedTemporaryFile
    if sys.version_info >= (3, 12):

        def patched(*args, **kwargs):
            kwargs.setdefault("delete_on_close", False)
            return original(*args, **kwargs)

    else:
        pending: list[str] = []

        def patched(*args, **kwargs):
            if kwargs.get("delete", True):
                kwargs["delete"] = False
                handle = original(*args, **kwargs)
                pending.append(handle.name)
                return handle
            return original(*args, **kwargs)

        @atexit.register
        def _cleanup() -> None:
            for name in pending:
                try:
                    os.unlink(name)
                except OSError:
                    pass

    tempfile.NamedTemporaryFile = patched  # type: ignore[assignment]


def import_fablib():
    ensure_home_env()
    patch_windows_tempfile()
    try:
        from fabrictestbed_extensions.fablib.fablib import FablibManager
    except ImportError:
        die(
            "fabrictestbed-extensions is not installed",
            f"pip install -r {HERE.relative_to(ROOT)}/requirements.txt\n\n"
            f"Note: this machine is on Python {sys.version_info.major}."
            f"{sys.version_info.minor}. fablib has a narrower supported range;"
            " if the install fails, use a 3.11 or 3.12 virtualenv.",
        )
    return FablibManager


# --------------------------------------------------------------------------- #
# Shell helpers
# --------------------------------------------------------------------------- #


def local(cmd: list[str], timeout: int = LOCAL_TIMEOUT, **kw) -> subprocess.CompletedProcess:
    """Run a command on this machine, echoing it first."""
    info(f"$ {' '.join(cmd)}")
    try:
        return subprocess.run(cmd, timeout=timeout, **kw)
    except subprocess.TimeoutExpired:
        die(f"timed out after {timeout}s: {' '.join(cmd)}")


# `node.execute()` returns (stdout, stderr) and no status code, so the status is
# synthesised: the command is followed by a printf that writes the shell's $? on
# its own line, and that line is split back off the tail of stdout here. Without
# it `check=True` could only ever inspect stderr, which means a failed
# `curl -sfL https://get.rke2.io | sudo sh -` was indistinguishable from a
# successful one -- and the run then spent 600 seconds in wait_for_apiserver
# before dying about journalctl, with the real reason on screen at second zero.
#
# A newline rather than `; ` joins the two, because several commands below end
# in a heredoc terminator that has to stay on a line of its own.
_RC_SENTINEL = "__fleetctl_rc__="


def _with_rc(cmd: str) -> str:
    return f'{cmd}\nprintf "\\n{_RC_SENTINEL}%s\\n" "$?"'


def _split_rc(raw: str) -> tuple[str, int | None]:
    """Peel the status sentinel off the end of stdout.

    Returns (output, rc), with rc None when the sentinel never arrived -- which
    means the shell died before the printf ran, or something ate stdout.
    """
    text = raw or ""
    index = text.rfind(_RC_SENTINEL)
    if index == -1:
        return text, None
    tail = text[index + len(_RC_SENTINEL):].strip().split()
    if not tail:
        return text, None
    try:
        return text[:index], int(tail[0])
    except ValueError:
        return text, None


def remote(node, cmd: str, label: str = "", check: bool = True,
           timeout: int = REMOTE_TIMEOUT, redact: str = "") -> str:
    """Run a command on a slice node over the bastion.

    fablib tunnels this for us, which is the whole reason a single script can
    provision the cluster without the operator opening an SSH session.

    With check=True a nonzero exit status is fatal and the message carries the
    command, the status and the *full* stderr -- not the last 160 characters of
    it, which is what the previous version could manage without a status code.
    """
    name = node.get_name()
    if label:
        info(f"[{name}] {label}")

    shown = redact_config(cmd, redact)
    try:
        stdout, stderr = node.execute(_with_rc(cmd), quiet=True, timeout=timeout)
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        if check:
            die(
                f"[{name}] could not run a command over the bastion: {exc}",
                f"$ {shown}\n\nThe node may be unreachable, or the lease may have"
                " expired -- `status` will say.",
            )
        warn(f"[{name}] command failed to run: {exc}")
        return ""

    body, rc = _split_rc(stdout or "")
    out = body.strip()
    err = redact_config((stderr or "").strip(), redact)

    if check and rc is None:
        die(
            f"[{name}] no exit status came back from the remote shell",
            f"$ {shown}\n\nstdout:\n{textwrap.indent(redact_config(out, redact), '  ')}"
            f"\n\nstderr:\n{textwrap.indent(err, '  ')}",
        )
    if check and rc != 0:
        die(
            f"[{name}] command failed (exit {rc})",
            f"$ {shown}\n\nstdout:\n{textwrap.indent(redact_config(out, redact), '  ')}"
            f"\n\nstderr:\n{textwrap.indent(err or '(empty)', '  ')}",
        )
    if check and err:
        # rc was 0, so this is chatter -- apt and curl both write to stderr on
        # success. Surfaced, not raised on.
        warn(f"[{name}] stderr: {err.splitlines()[-1][:160]}")
    return out


# --------------------------------------------------------------------------- #
# Stage: slice
# --------------------------------------------------------------------------- #


def connect(cfg: Config):
    FablibManager = import_fablib()
    try:
        fablib = FablibManager()
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        die(
            f"could not initialise fablib: {exc}",
            "A 401/403 here almost always means an expired token: download a"
            " fresh one from the FABRIC portal to FABRIC_TOKEN_LOCATION.",
        )
    return fablib


# A project without VM.NoLimitRAM may not provision a VM with more than this
# much memory. The orchestrator enforces it at submission and fails the entire
# slice with HTTP 500 "Internal Server Error", putting the real reason only in
# the X-Error header -- so it is worth checking here instead.
PER_VM_RAM_CAP_GB = 10
NO_RAM_LIMIT_TAGS = ("VM.NoLimitRAM", "VM.NoLimit")


def check_project_limits(fablib, cfg: Config) -> None:
    """Fail before submission if a node exceeds the project's per-VM RAM cap.

    Policy is evaluated by FABRIC's PDP only once the whole slice is submitted,
    and a violation reads as an internal server error. Catching it here costs
    one API call and names the tag to ask for.
    """
    oversized = [n for n in cfg.nodes if n.ram > PER_VM_RAM_CAP_GB]
    if not oversized:
        return

    try:
        projects = fablib.get_manager().get_project_info(
            project_id=os.environ["FABRIC_PROJECT_ID"]
        )
        tags = set(projects[0].get("tags") or []) if projects else set()
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        # Not worth blocking a submission over: the orchestrator is still the
        # authority, and this check is only here to make its refusal legible.
        warn(f"could not read project tags ({exc}); skipping the RAM check")
        return

    if any(tag in tags for tag in NO_RAM_LIMIT_TAGS):
        return

    names = ", ".join(f"{n.name} ({n.ram}GB)" for n in oversized)
    die(
        f"project '{projects[0].get('name')}' caps VMs at {PER_VM_RAM_CAP_GB}GB RAM",
        f"Over the cap: {names}\n\n"
        f"Project tags: {', '.join(sorted(tags)) or '(none)'}\n\n"
        f"Either ask a project lead for the {NO_RAM_LIMIT_TAGS[0]} tag, or lower\n"
        f"the ram= values in Config.nodes. The tiers are what the Kubernetes\n"
        f"overlay pins to, not the sizes, so trimming them changes nothing\n"
        f"about where workloads land.",
    )


def find_slice(fablib, name: str):
    """Return the named slice, or None if it does not exist.

    fablib's own get_slice *raises* when nothing matches rather than returning
    None, so every caller below would otherwise need its own try/except -- and
    "no slice yet" is the normal state for the first `up`, not an error. The
    message is matched rather than the exception type because fablib raises
    bare Exceptions, and swallowing all of them here would hide an expired
    token as "no slice".
    """
    try:
        return fablib.get_slice(name=name)
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        if "unable to find slice" in str(exc).lower():
            return None
        raise


# Slice states, by name. Compared as strings throughout: fablib's SliceState is
# an enum whose __str__ returns the member name, and this file already compares
# states as strings -- which is what keeps fablib out of this module's import
# graph. The full set is Nascent, Configuring, StableError, StableOK, Closing,
# Dead, Modifying, ModifyError, ModifyOK, AllocatedError, AllocatedOK.
#
# Closing is the dangerous one: the slice still holds its VMs while the testbed
# releases them, and it is invisible to every name lookup.
SLICE_STATES_TEARING_DOWN = ("Closing",)
# Finished releasing. Harmless to create alongside -- fablib's own docstring
# notes that Dead slices may legitimately share a name.
SLICE_STATES_GONE = ("Dead",)

# How long to wait for a Closing slice to finish releasing before giving up and
# telling the operator to re-run. Bounded on purpose: blocking indefinitely on a
# testbed-side teardown is its own failure mode.
TEARDOWN_WAIT_SECONDS = 600
TEARDOWN_POLL_SECONDS = 20


def slice_state_of(slice_) -> str:
    """A slice's state as a plain string, never raising."""
    try:
        return str(slice_.get_state() or "Unknown")
    except Exception:  # noqa: BLE001 - fablib raises bare Exceptions
        return "Unknown"


def find_slices_any_state(fablib, name: str) -> list:
    """Every slice carrying this name, **including Dead and Closing ones**.

    `find_slice` cannot see those, and that blindness is the whole of C-009.
    `FablibManager.get_slice(name=)` queries with
    `excludes=[SliceState.Dead, SliceState.Closing]`, and its own docstring says
    "Dead and Closing slices may have non-unique names and must be queried by
    slice_id" -- so a slice that is mid-teardown is simply absent from a name
    lookup. `get_slices(excludes=[])` is documented as returning "a list of all
    slices", which is the one path that can see it.

    The name filter is applied here rather than passed as `slice_name=` because
    that parameter exists on `FablibManager.get_slices` but not on the
    module-level `fablib.get_slices`, and this has to work against either.
    """
    slices = fablib.get_slices(excludes=[])
    found = []
    for candidate in slices or []:
        try:
            if candidate.get_name() == name:
                found.append(candidate)
        except Exception:  # noqa: BLE001 - a broken entry must not hide the rest
            continue
    return found


def check_no_teardown_in_progress(fablib, cfg: Config,
                                  deadline: int = TEARDOWN_WAIT_SECONDS,
                                  poll: int = TEARDOWN_POLL_SECONDS) -> None:
    """Refuse to create a slice while one of the same name is still releasing.

    This needs no user error at all. A lease expires, the testbed moves the
    slice to Closing, and from that moment `find_slice` reports nothing -- so
    `build_slice` would `new_slice()` + `submit()` a **second slice with the
    same name while the first still holds its five VMs.** Two slices' worth of
    VMs charged against one quota, with no prompt and no message.

    It is also outside the frame of the C-008 work: `slice_was_submitted` and
    `destroy_on_error` reason about a single slice object, so an orphan created
    this way is invisible to both.
    """
    try:
        candidates = find_slices_any_state(fablib, cfg.slice_name)
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        # Warn and proceed rather than block. The orchestrator is still the
        # authority, and refusing every create on a transient read failure is a
        # worse outcome than the risk being named -- but it *is* named, because
        # proceeding silently is how the duplicate happens.
        warn(f"could not list existing slices ({exc}), so this cannot check for")
        warn("a same-named slice that is still being torn down.")
        info("If a slice named "
             f"'{cfg.slice_name}' expired recently, check before continuing:")
        info("")
        info("    python deploy/fabric/fleetctl.py status")
        return

    tearing = [s for s in candidates
               if slice_state_of(s) in SLICE_STATES_TEARING_DOWN]
    if not tearing:
        gone = [s for s in candidates if slice_state_of(s) in SLICE_STATES_GONE]
        if gone:
            # Expected and harmless: the resources are already released.
            info(f"{len(gone)} finished (Dead) slice(s) named "
                 f"'{cfg.slice_name}' exist; they hold nothing.")
        unexpected = [s for s in candidates
                      if slice_state_of(s) not in
                      SLICE_STATES_TEARING_DOWN + SLICE_STATES_GONE]
        if unexpected:
            # find_slice said there was nothing, and a full listing disagrees
            # about a state it should have been able to see. Creating now would
            # duplicate a live slice, so stop rather than guess.
            states = ", ".join(slice_state_of(s) for s in unexpected)
            die(
                f"a slice named '{cfg.slice_name}' already exists ({states}), "
                "but the name lookup did not find it",
                "Creating now would make a second slice with the same name, and"
                " both\nwould hold VMs against your quota.\n\n"
                "Inspect it and delete it if it is not wanted:\n\n"
                "    python deploy/fabric/fleetctl.py status\n"
                f"    {MANUAL_DESTROY}",
            )
        return

    stage(f"waiting for {len(tearing)} slice(s) named '{cfg.slice_name}' to "
          f"finish tearing down")
    info("A Closing slice still holds its VMs, and it is invisible to a name")
    info("lookup -- so creating now would quietly double your quota usage.")

    started = time.monotonic()
    while True:
        remaining_wait = deadline - (time.monotonic() - started)
        if remaining_wait <= 0:
            break
        time.sleep(min(poll, max(1, int(remaining_wait))))
        try:
            still = [s for s in find_slices_any_state(fablib, cfg.slice_name)
                     if slice_state_of(s) in SLICE_STATES_TEARING_DOWN]
        except Exception as exc:  # noqa: BLE001
            warn(f"could not re-check the teardown: {exc}")
            break
        if not still:
            ok("teardown finished; it is safe to create")
            return
        info(f"still Closing after {int(time.monotonic() - started)}s")

    waited = int(time.monotonic() - started)
    die(
        f"a slice named '{cfg.slice_name}' is still tearing down after {waited}s",
        "It still holds its VMs, so creating a second slice with the same name"
        " now\nwould charge two slices' worth of resources to one quota -- and"
        " because a\nClosing slice is invisible to a name lookup, nothing"
        " downstream would\nnotice.\n\n"
        "Teardown is testbed-side and usually finishes in a few minutes. Wait,"
        " then\nre-run the same command:\n\n"
        "    python deploy/fabric/fleetctl.py status     # shows what it can see\n"
        "    python deploy/fabric/fleetctl.py up\n\n"
        "If it never clears, the FABRIC portal lists slices in every state.",
    )


def warn_on_duplicate_slices(fablib, cfg: Config) -> None:
    """After a create: if more than one slice carries this name, say so loudly.

    The pre-flight check closes the race it can see, but a teardown that starts
    *during* submit would slip past it. Two sets of VMs quietly billed to one
    quota is exactly the harm worth one extra read to rule out.
    """
    try:
        candidates = find_slices_any_state(fablib, cfg.slice_name)
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        warn(f"could not check for duplicate slices: {exc}")
        return

    holding = [s for s in candidates
               if slice_state_of(s) not in SLICE_STATES_GONE]
    if len(holding) <= 1:
        return

    warn("=" * 66)
    warn(f"{len(holding)} slices named '{cfg.slice_name}' now exist, and more")
    warn("than one is holding resources. This charges several slices' worth of")
    warn("VMs against a single project quota.")
    for candidate in holding:
        state = slice_state_of(candidate)
        try:
            sid = candidate.get_slice_id()
        except Exception:  # noqa: BLE001
            sid = "(id unavailable)"
        warn(f"  state={state:14s} id={sid}")
    warn("")
    warn("`destroy` resolves by name and cannot distinguish them. Delete the")
    warn("unwanted one by slice_id from the FABRIC portal, which lists every")
    warn("state -- a name lookup here cannot see a Closing or Dead slice.")
    warn("=" * 66)


def pick_site(fablib, cfg: Config) -> str:
    if cfg.site:
        return cfg.site
    cores, ram, disk = cfg.total()
    info(f"looking for a site with {cores} cores / {ram}GB RAM / {disk}GB disk")
    site = fablib.get_random_site(
        filter_function=lambda s: (
            s["cores_available"] > cores
            and s["ram_available"] > ram
            and s["disk_available"] > disk
        )
    )
    if not site:
        die(
            "no FABRIC site currently advertises enough free capacity",
            "Check the portal's resource view, then pass --site explicitly or"
            " trim the sizing in Config.nodes.",
        )
    return site


def build_slice(fablib, cfg: Config, on_create=None,
                deadline: int = TEARDOWN_WAIT_SECONDS,
                poll: int = TEARDOWN_POLL_SECONDS):
    """Create the slice, or return the existing one untouched.

    `on_create(slice_, created_here)` is called as soon as the slice object
    exists -- which for a new slice is *before* submit() is called, not after it
    returns. That ordering is the whole point: submit(wait=True) blocks for up
    to 1800 seconds, Ctrl-C during it is the single most likely way out of a
    30-minute run, and at that moment the orchestrator already holds the create
    request and goes on provisioning five VMs server-side with nobody watching.
    A caller that only learns the slice from the return value cannot say
    anything useful about that case, because the return never happens.
    """
    existing = find_slice(fablib, cfg.slice_name)
    if existing is not None:
        state = existing.get_state()
        ok(f"slice '{cfg.slice_name}' already exists ({state})")
        if state not in ("StableOK", "ModifyOK"):
            warn(f"state is {state}; if this is wrong, run `destroy` and retry")
        if on_create:
            on_create(existing, False)
        return existing

    # Nothing was found by name -- but "not visible" is not "not there". A slice
    # whose lease just expired is in Closing, still holding its five VMs, and
    # absent from every name lookup. Creating now would duplicate it.
    check_no_teardown_in_progress(fablib, cfg, deadline=deadline, poll=poll)

    check_project_limits(fablib, cfg)
    site = pick_site(fablib, cfg)
    cores, ram, disk = cfg.total()
    stage(f"creating slice '{cfg.slice_name}' at {site}  ({cores}c/{ram}GB/{disk}GB)")

    slice_ = fablib.new_slice(name=cfg.slice_name)
    if on_create:
        on_create(slice_, True)
    # One L3 FABNetv4 network, so the nodes get routable addresses and the sims
    # can reach edge-1's NodePort the way a real device would (§10).
    net = slice_.add_l3network(name=cfg.network_name, type="IPv4")

    for node_cfg in cfg.nodes:
        node = slice_.add_node(
            name=node_cfg.name,
            site=site,
            cores=node_cfg.cores,
            ram=node_cfg.ram,
            disk=node_cfg.disk,
            image=cfg.image,
        )
        iface = node.add_component(
            model="NIC_Basic", name=f"{node_cfg.name}-nic"
        ).get_interfaces()[0]
        net.add_interface(iface)
        info(f"{node_cfg.name:9s} tier={node_cfg.tier:9s} "
             f"{node_cfg.cores}c/{node_cfg.ram}GB/{node_cfg.disk}GB")

    # lease_in_hours is not optional. Left unset, fablib passes lease_end_time
    # and lifetime through to orchestrator_proxy.create() as None, and its
    # documented default is 24 *hours* -- so a Config that says 14 days got a
    # slice the testbed reclaimed the next morning. The user then re-runs a
    # command and gets "Node cp-1 is in state None, cannot execute command",
    # which says nothing at all about a lease.
    hours = cfg.lease_days * 24
    info(f"submitting with a {cfg.lease_days}-day ({hours}h) lease -- "
         f"this usually takes several minutes")
    slice_.submit(wait=True, progress=True, lease_in_hours=hours)
    ok("slice is up")
    # A teardown that began *during* submit would have slipped past the
    # pre-flight check, so confirm this is the only slice holding the name.
    warn_on_duplicate_slices(fablib, cfg)
    return slice_


def slice_nodes_by_name(slice_, cfg: Config) -> dict:
    """{name: node} for the slice, dying legibly when Config and slice differ.

    A partially-provisioned slice, or a Config.nodes the READMEs invite you to
    edit, otherwise produces a bare `KeyError: 'edge-1'` several stages in.
    """
    by_name = {n.get_name(): n for n in slice_.get_nodes()}
    missing = [n.name for n in cfg.nodes if n.name not in by_name]
    if missing:
        die(
            f"slice '{cfg.slice_name}' is missing {len(missing)} node(s) "
            f"Config expects: {', '.join(missing)}",
            f"The slice has: {', '.join(sorted(by_name)) or '(none)'}\n\n"
            "Either the slice is only partly provisioned (`status` will say), or\n"
            "Config.nodes has been edited to names the slice does not carry.",
        )
    return by_name


def node_fabnet_address(node, subnet: str) -> str:
    """The address from `subnet` already configured on this node, or "".

    Read off the node rather than recomputed, so a second `up` adopts what is
    there instead of assigning a fresh address from an arithmetic list that has
    no idea what is already in use.
    """
    try:
        network = ipaddress.ip_network(subnet, strict=False)
    except ValueError:
        return ""
    out = remote(node, "ip -4 -o addr show", check=False, timeout=PROBE_TIMEOUT)
    for line in out.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        candidate = fields[3].split("/")[0]
        try:
            if ipaddress.ip_address(candidate) in network:
                return candidate
        except ValueError:
            continue
    return ""


def configure_network(slice_, cfg: Config) -> tuple[dict[str, str], str]:
    """Give every node a FABNetv4 address and a route to the rest of FABNet.

    Returns {node name: address} and the subnet in CIDR form. Both are what the
    Kubernetes overlay's placeholders get filled with, which is why they are
    read back from the slice rather than configured from a constant.

    Assignment is keyed by Config.nodes order, *not* by the order
    Slice.get_nodes() happens to return. That ordering is `list(dict.values())`
    over a dict rebuilt from the FIM topology on every call -- an implementation
    detail, not a documented guarantee -- and get_available_ips() is purely
    arithmetic (gateway+1, gateway+2, ...) with no knowledge of what is already
    assigned. Popping positionally off one with the other therefore reshuffled
    the whole map if the ordering ever shifted, which silently relabels
    control_addr and edge_addr: the API server gets the wrong advertise-address
    and tls-san, and the ingest certificate's SANs cover an address no sim
    dials. Every pod Running, every handshake failing -- the exact outcome the
    whole discover-rather-than-type design exists to prevent.
    """
    stage("configuring FABNetv4 addresses")
    net = slice_.get_network(name=cfg.network_name)
    subnet = net.get_subnet()
    gateway = net.get_gateway()
    available = list(net.get_available_ips() or [])
    info(f"subnet {subnet}  gateway {gateway}")

    by_name = slice_nodes_by_name(slice_, cfg)
    addresses: dict[str, str] = {}
    for index, node_cfg in enumerate(cfg.nodes):
        node = by_name[node_cfg.name]

        adopted = node_fabnet_address(node, str(subnet))
        if adopted:
            addresses[node_cfg.name] = adopted
            info(f"{node_cfg.name:9s} {adopted}  (already configured -- adopted)")
            continue

        if index >= len(available):
            die(
                f"the {cfg.network_name} subnet has no free address for "
                f"{node_cfg.name}",
                f"subnet {subnet} offered {len(available)} address(es) for "
                f"{len(cfg.nodes)} nodes.",
            )
        addr = available[index]
        iface = node.get_interface(network_name=cfg.network_name)
        try:
            iface.ip_addr_add(addr=addr, subnet=subnet)
            node.ip_route_add(subnet=FABNET_V4, gateway=gateway)
        except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
            # Fatal, not a warn. The previous version warned and then recorded
            # the address anyway, so the remaining 20 minutes of the run
            # proceeded on the premise that a node carried an address it did
            # not have.
            die(
                f"[{node_cfg.name}] could not configure {addr} on "
                f"{cfg.network_name}: {exc}",
                "Nothing downstream is safe once a node's address is unknown: "
                "the\nAPI server's tls-san and the ingest certificate's SANs are "
                "both\nbuilt from these. Re-run `up --only slice` once the node "
                "is\nreachable, or `status` to see where the slice stands.",
            )
        addresses[node_cfg.name] = str(addr)
        info(f"{node_cfg.name:9s} {addr}")

    return addresses, str(subnet)


# --------------------------------------------------------------------------- #
# Stage: RKE2
# --------------------------------------------------------------------------- #


# RKE2 picks its cluster and service CIDRs from the node's primary address at
# first start. On FABRIC a VM's primary address is its IPv6 management address,
# so an unconfigured install comes up IPv6-only: the kubernetes Service lands on
# fd00:43::1 and canal's install-cni dies with an i/o timeout reaching it, which
# leaves every agent NotReady and reads as a CNI problem rather than an
# addressing one.
#
# Everything this project does is IPv4 -- FABNetv4 addresses, the NodePort the
# sims dial, the ipBlock in the NetworkPolicy, the IPs in the ingest
# certificate. So the families are pinned rather than detected. These are RKE2's
# own IPv4 defaults, stated explicitly; neither overlaps FABNetv4's 10.128/10.
CLUSTER_CIDR = "10.42.0.0/16"
SERVICE_CIDR = "10.43.0.0/16"
CLUSTER_DNS = "10.43.0.10"


def rke2_config(tier: str, extra: str = "", *, server: bool = False,
                node_ip: str | None = None) -> str:
    """The /etc/rancher/rke2/config.yaml body for one node.

    node-label is the load-bearing part: deploy/k8s/overlays/fabric/placement.yaml
    pins every workload with nodeSelector tier=..., so a node that comes up
    without its label leaves pods Pending with no other symptom.

    Assembled line by line rather than from an indented f-string. The previous
    version interpolated `extra` into an indented template and then called
    textwrap.dedent -- but dedent strips the *common* leading whitespace, and
    `extra`'s second and later lines bring their own indentation (zero, for
    `token:`). So dedent measured the wrong prefix: the template lines stayed
    indented and the injected ones did not, producing a file that is not valid
    YAML at all.

    RKE2 then read it leniently instead of refusing it, which is what made this
    expensive. The server kept its node-label and came up healthy while
    silently dropping tls-san; the agents lost both `server` and `token` and
    died with "Error: --token is required" on a file that visibly contained a
    token. Building the text explicitly removes the whole class.

    write-kubeconfig-mode is server-only: an agent warns "Unknown flag ...
    skipping", and a warning that is always present is a warning nobody reads.
    """
    lines: list[str] = []
    if server:
        lines.append('write-kubeconfig-mode: "0644"')
    # node-ip pins the kubelet to the FABNetv4 address. Without it the node
    # registers under its IPv6 management address, and the API server then
    # cannot reach the kubelet on :10250 -- `kubectl logs` fails with a 502
    # from the supervisor proxy.
    if node_ip:
        lines.append(f'node-ip: "{node_ip}"')
    lines += ["node-label:", f'  - "tier={tier}"']
    lines += [line.rstrip() for line in extra.strip().splitlines() if line.strip()]
    return "\n".join(lines) + "\n"


def configure_node_routes(node, addr: str, gateway: str) -> None:
    """Give the node IPv4 routes that Kubernetes assumes already exist.

    FABRIC VMs route externally over IPv6 only: the IPv4 table holds the
    management /23, the FABNetv4 /24 and nothing else -- no default route. The
    kernel therefore has no route covering the service CIDR, so a connection to
    a ClusterIP fails at connect() with ENETUNREACH *before* kube-proxy's DNAT
    rules are consulted. The rules are installed and correct; the packet never
    reaches them.

    That is what stops the cluster bootstrapping: canal's install-cni has to
    POST to the kubernetes Service to mint its own kubeconfig token, and it
    dies with "network is unreachable" on every node, so the CNI never lands
    and every node stays NotReady.

    A route for the service CIDR is enough. The lookup then succeeds, DNAT
    rewrites the destination to a real endpoint, and the packet is rerouted to
    an address that is genuinely on-link -- nothing ever ARPs for a ClusterIP.
    The pod CIDR is left to canal, which installs more specific routes itself.

    The FABNet route is re-applied here too: fablib's ip_route_add reported no
    error but left no route behind, and the nodes need it to reach anything on
    the testbed outside their own subnet.
    """
    iface = fabnet_iface(node, addr)
    if not iface:
        warn(f"[{node.get_name()}] no interface carries {addr}; skipping routes")
        return

    remote(node, f"sudo ip route replace {SERVICE_CIDR} dev {iface}", check=False,
           timeout=PROBE_TIMEOUT)
    remote(node, f"sudo ip route replace {FABNET_V4} via {gateway} dev {iface}",
           check=False, timeout=PROBE_TIMEOUT)
    # Calico gives every pod `default via 169.254.1.1` and answers the ARP for
    # it with proxy_arp on the host side of the veth. The kernel only proxies
    # ARP for an address it has a route to, and on a normal node the default
    # route covers it. There is no IPv4 default route here, so without this the
    # pod cannot resolve its own gateway and reaches nothing at all -- which
    # looks like broken policy rather than broken routing, because the CNI,
    # felix and the veths all report healthy.
    remote(node, f"sudo ip route replace 169.254.0.0/16 dev {iface} scope link",
           check=False, timeout=PROBE_TIMEOUT)
    # The first usable address in the service CIDR -- the kubernetes Service
    # itself -- derived rather than written out twice.
    probe_addr = next(ipaddress.ip_network(SERVICE_CIDR).hosts())
    check = remote(node, f"ip route get {probe_addr} 2>&1 | head -1", check=False,
                   timeout=PROBE_TIMEOUT)
    if "unreachable" in check.lower():
        die(
            f"{node.get_name()} still cannot route the service CIDR",
            f"interface={iface}\n{check}",
        )
    ok(f"{node.get_name()}: {iface} routes {SERVICE_CIDR} and {FABNET_V4}")


def fabnet_iface(node, addr: str) -> str:
    """Name of the interface carrying this node's FABNetv4 address."""
    return remote(
        node,
        f"ip -4 -o addr show | awk -v a='{addr}/' '$4 ~ a {{print $2; exit}}'",
        check=False,
        timeout=PROBE_TIMEOUT,
    ).strip()


def configure_cni(node, iface: str) -> None:
    """Pin canal to the FABNetv4 interface.

    Flannel chooses its interface by looking up the IPv4 *default route*, and
    FABRIC VMs have none -- they route externally over IPv6 only. So flannel
    exits with "failed to get default interface: unable to find default route"
    and canal crash-loops on every node, even though the CNI binaries are
    installed and the nodes report Ready. Calico's address autodetection has
    the same default and would pick the management interface rather than
    FABNetv4.

    Dropped into the server's manifests directory rather than applied with
    kubectl: RKE2 reconciles that directory, so the override survives a restart
    and is reapplied if the chart is upgraded.
    """
    body = textwrap.dedent(
        f"""\
        apiVersion: helm.cattle.io/v1
        kind: HelmChartConfig
        metadata:
          name: rke2-canal
          namespace: kube-system
        spec:
          valuesContent: |-
            flannel:
              iface: "{iface}"
            calico:
              ipAutoDetectionMethod: "interface={iface}"
        """
    )
    path = "/var/lib/rancher/rke2/server/manifests/rke2-canal-config.yaml"
    remote(node, f"sudo tee {path} >/dev/null <<'EOF'\n{body}EOF",
           f"pinning canal to {iface}")
    ok(f"wrote {path}")


def service_is_active(node, unit: str) -> bool:
    """True only when systemd reports exactly "active".

    `"active" in output` is wrong, and it fails in the most damaging direction:
    systemctl prints **inactive** for a unit that does not exist, and "inactive"
    contains "active" as a substring. So a brand-new node looked like one where
    RKE2 was already running, the installer was skipped on all five nodes, and
    the first thing to actually touch the cluster -- reading the join token --
    failed on a file that was never created.

    Compare the last line exactly. systemctl's vocabulary here is active /
    inactive / failed / activating / deactivating / unknown, and only the first
    means the service is up.
    """
    out = remote(node, f"systemctl is-active {unit} 2>/dev/null || true",
                 check=False, timeout=PROBE_TIMEOUT)
    lines = [line.strip() for line in out.splitlines() if line.strip()]
    return bool(lines) and lines[-1] == "active"


def write_rke2_config(node, body: str, redact: str = "") -> None:
    """Write /etc/rancher/rke2/config.yaml, then read it back and compare.

    The heredoc is quoted ('EOF') so the remote shell performs no substitution,
    and the result is verified rather than assumed. A config that arrives
    mangled is precisely the failure this guards against: RKE2 reads a broken
    config.yaml leniently instead of refusing it, so the damage surfaces later
    as a missing node label or a missing token -- never as a parse error.

    The mismatch dump is redacted. For every agent, `body` carries the cluster
    join token, which is cluster-admin-equivalent -- enough to join an arbitrary
    node -- and this is the one error path that prints the config verbatim, at
    exactly the moment a user is most likely to paste the output into a bug
    report, a chat or a CI log. The token line is replaced structurally as well
    as by value, so a read-back carrying a *different* token is covered too.
    """
    remote(node, "sudo mkdir -p /etc/rancher/rke2", "writing config",
           timeout=PROBE_TIMEOUT)
    remote(node,
           f"sudo tee /etc/rancher/rke2/config.yaml >/dev/null <<'EOF'\n{body}EOF",
           redact=redact)
    back = remote(node, "sudo cat /etc/rancher/rke2/config.yaml", check=False,
                  timeout=PROBE_TIMEOUT)
    if back.strip() != body.strip():
        die(
            f"config.yaml on {node.get_name()} does not match what was sent",
            "Sent:\n" + textwrap.indent(redact_config(body, redact), "    ")
            + "\nGot back:\n" + textwrap.indent(redact_config(back, redact), "    "),
        )


# Aggregate ceilings for the two hand-rolled retry loops. Per-attempt bounds
# alone do not cap a loop: at 60 attempts of (10 s sleep + up to PROBE_TIMEOUT)
# the API-server wait could run ~70 minutes, and the registration wait ~3.9
# hours, which is indistinguishable from a hang to the operator watching it.
# The attempt count stays as the normal exit; the deadline is the backstop for
# the case where every probe is itself slow.
APISERVER_DEADLINE = 900  # 15 min
REGISTRATION_DEADLINE = 900  # 15 min


def wait_for_apiserver(node, attempts: int = 60,
                       deadline: int = APISERVER_DEADLINE) -> None:
    info("waiting for the API server (this takes a couple of minutes)")
    started = time.monotonic()
    for attempt in range(attempts):
        time.sleep(10)
        probe = remote(
            node,
            "sudo /var/lib/rancher/rke2/bin/kubectl "
            "--kubeconfig /etc/rancher/rke2/rke2.yaml get --raw /readyz "
            "2>/dev/null || true",
            check=False,
            timeout=PROBE_TIMEOUT,
        )
        if "ok" in probe:
            ok(f"API server ready after {(attempt + 1) * 10}s")
            return
        if time.monotonic() - started > deadline:
            break
    waited = int(time.monotonic() - started)
    die(
        f"the RKE2 API server never became ready (gave up after {waited}s)",
        f"Inspect it with:  journalctl -u rke2-server -n 100\n"
        f"on {node.get_name()} ({node.get_management_ip()})",
    )


def rke2_install_command(cfg: Config, agent: bool = False) -> str:
    """The installer invocation, downloaded to a file and *then* run.

    Not `curl -sfL https://get.rke2.io | sudo sh -`. In a pipeline POSIX sh
    reports the status of the *last* command, so when curl -f fails on an HTTP
    error or cannot resolve the host, `sh -` reads an empty stdin and exits 0 --
    the pipeline succeeds, nothing is installed, and the synthesised exit status
    this file now collects would report success. `curl -o` followed by `&&`
    short-circuits instead, so the status that comes back is curl's.

    That is the whole point of the check: the README itself raises "if the
    FABRIC VMs turn out to have no usable outbound internet", and in that case
    the run previously spent 600 seconds in wait_for_apiserver before dying
    about journalctl, with `curl: (6) Could not resolve host` on screen at
    second zero.
    """
    env = ""
    if cfg.rke2_version:
        env += f"INSTALL_RKE2_VERSION={cfg.rke2_version} "
    if agent:
        env += "INSTALL_RKE2_TYPE=agent "
    script = "/tmp/rke2-install.sh"
    return (
        f"curl -sfL https://get.rke2.io -o {script} "
        f"&& sudo {env}sh {script}"
    )


def install_server(node, cfg: Config, control_addr: str) -> str:
    """Install the RKE2 server on cp-1 and return the cluster join token."""
    stage(f"installing RKE2 server on {node.get_name()}")

    # tls-san covers the addresses the API server will be reached on: the
    # FABNetv4 address, and 127.0.0.1 because the fetched kubeconfig is used
    # through an SSH tunnel.
    # ingress-controller: RKE2 v1.36 deploys traefik by default and writes
    # rke2-ingress-nginx.yaml as a "# disabled by configuration" stub. This
    # project's only Ingress asks for ingressClassName: nginx, and the fabric
    # overlay's HelmChartConfig reconfigures `rke2-ingress-nginx` onto NodePort
    # 30080 -- neither of which means anything under traefik. Asking for
    # ingress-nginx keeps kind and FABRIC on the same manifests, which is the
    # property the overlay exists to preserve. The first value listed also
    # becomes the default IngressClass.
    extra = textwrap.dedent(
        f"""\
        advertise-address: "{control_addr}"
        cluster-cidr: "{CLUSTER_CIDR}"
        service-cidr: "{SERVICE_CIDR}"
        cluster-dns: "{CLUSTER_DNS}"
        ingress-controller:
          - "ingress-nginx"
        tls-san:
          - "{control_addr}"
          - "127.0.0.1"
          - "localhost"
        """
    )
    desired = rke2_config(cfg.control.tier, extra, server=True,
                          node_ip=control_addr)

    if service_is_active(node, "rke2-server"):
        # Converge the config even when the service is up, instead of trusting
        # that a running server was configured correctly. A malformed config is
        # exactly the case that leaves rke2-server healthy and missing tls-san,
        # and "already running" would otherwise make that permanent.
        current = remote(node, "sudo cat /etc/rancher/rke2/config.yaml 2>/dev/null || true",
                         check=False)
        if current.strip() == desired.strip():
            ok("rke2-server already running, config matches")
        else:
            warn("rke2-server is running with a different config -- rewriting")
            write_rke2_config(node, desired)
            remote(node, "sudo systemctl restart rke2-server", "restarting",
                   timeout=INSTALL_TIMEOUT)
            wait_for_apiserver(node)
    else:
        write_rke2_config(node, desired)
        remote(node, rke2_install_command(cfg), "running the installer",
               timeout=INSTALL_TIMEOUT)
        remote(node, "sudo systemctl enable --now rke2-server", "starting",
               timeout=INSTALL_TIMEOUT)
        wait_for_apiserver(node)

    token = remote(node, "sudo cat /var/lib/rancher/rke2/server/node-token")
    if not token:
        die("could not read the cluster join token from cp-1")
    # Registered before it is ever interpolated into a config body, so every
    # later print site scrubs it whether or not that site remembered to.
    register_secret(token)
    return token


# How long to let an agent settle before asking systemd what it thinks. The
# previous five seconds was far too short for a unit that has to pull images and
# join a cluster, so "activating" was routinely read as a failure and -- worse,
# since the result was only a warn -- a genuine failure was read as noise.
AGENT_SETTLE_ATTEMPTS = 12
AGENT_SETTLE_INTERVAL = 10


def install_agent(node, tier: str, cfg: Config, control_addr: str, token: str,
                  node_ip: str | None = None) -> str:
    """Install and start the RKE2 agent. Returns "" on success, else why not.

    The failure is returned rather than raised so cmd_up can report *every*
    failed node at once instead of dying on the first -- but it is no longer a
    warn the run continues past. An agent that never joins leaves nats-0 and
    timescaledb-0 Pending on nodeSelector tier=state forever, and the only
    visible symptom is ingest-api crash-looping on a NATS timeout several
    minutes and two stages later.
    """
    name = node.get_name()
    if service_is_active(node, "rke2-agent"):
        ok(f"{name}: rke2-agent already running")
        return ""

    info(f"[{name}] installing agent (tier={tier})")
    extra = f'server: "https://{control_addr}:9345"\ntoken: "{token}"\n'
    write_rke2_config(node, rke2_config(tier, extra, node_ip=node_ip),
                      redact=token)
    remote(node, rke2_install_command(cfg, agent=True), "running the installer",
           timeout=INSTALL_TIMEOUT)
    # restart, not enable --now: a crash-looping unit from a previous run is
    # already enabled and "activating", so --now is a no-op and the new config
    # never gets picked up.
    remote(node, "sudo systemctl enable rke2-agent", timeout=INSTALL_TIMEOUT)
    remote(node, "sudo systemctl restart rke2-agent", timeout=INSTALL_TIMEOUT)

    state = ""
    waited = 0
    for _ in range(AGENT_SETTLE_ATTEMPTS):
        time.sleep(AGENT_SETTLE_INTERVAL)
        waited += AGENT_SETTLE_INTERVAL
        if service_is_active(node, "rke2-agent"):
            ok(f"{name}: agent started (active after {waited}s)")
            return ""
        state = remote(node, "systemctl is-active rke2-agent 2>/dev/null || true",
                       check=False, timeout=PROBE_TIMEOUT)
        if "failed" in state:
            break  # no point waiting out the clock on a unit systemd gave up on

    return (f"{name}: rke2-agent is '{state.strip() or 'unknown'}' after "
            f"{waited}s -- journalctl -u rke2-agent -n 50")


def write_private_file(path: Path, text: str) -> None:
    """Create `path` with mode 0600 from the outset, never widened later.

    `write_text()` followed by `chmod(0o600)` leaves the file at 0644 & ~umask
    for the window between the two statements, and this file is a cluster-admin
    credential. os.open with the mode in the create call closes the window:
    POSIX applies it at creation. O_TRUNC rather than O_EXCL so a re-fetch
    overwrites, but note that truncating an *existing* file keeps its existing
    mode -- hence the explicit chmod after, which on a file we already own
    cannot fail for the reason the old `except OSError: pass` was hiding.
    """
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    # Only os.fdopen is guarded. Once it succeeds the handle owns the
    # descriptor and `with` closes it exactly once -- wrapping the write too
    # would close an already-closed fd on the way out and replace the real
    # error (ENOSPC, say) with EBADF.
    try:
        handle = os.fdopen(fd, "w", encoding="utf-8", newline="\n")
    except BaseException:
        os.close(fd)
        raise
    with handle:
        handle.write(text)
    try:
        os.chmod(path, 0o600)
    except OSError as exc:
        # A warn, not a pass. On Windows chmod cannot express this and
        # restrict_to_current_user does the real work; on POSIX a failure here
        # means the credential is readable by someone and must be said out loud.
        warn(f"could not set 0600 on {path.name}: {exc}")


def restrict_to_current_user(path: Path) -> None:
    """Take every other account off `path`'s ACL. Windows only; a no-op elsewhere.

    Factored out of harden_key_file, which has always done this for the three
    SSH keys. The fetched kubeconfig needs it for exactly the same reason and
    was not getting it: Windows' security descriptor is inherited from the
    directory and chmod does not touch it, so mode bits alone protect nothing.

    The grant is F and not R on purpose -- read-only would stop a later run from
    replacing the file, and what matters is that *other* accounts have none.
    """
    if sys.platform != "win32" or not path.is_file():
        return
    user = f"{os.environ.get('USERDOMAIN', '')}\\{os.environ.get('USERNAME', '')}"
    result = local(
        ["icacls", str(path), "/inheritance:r", "/grant:r", f"{user}:F"],
        capture_output=True, text=True,
    )
    if result.returncode == 0:
        ok(f"{path.name}: restricted to {user}")
    else:
        warn(f"{path.name}: icacls failed -- {(result.stderr or '').strip()[:120]}")


def cp_kubectl(node, args: str, check: bool = False) -> str:
    """Run kubectl on cp-1 itself, against RKE2's own kubeconfig.

    Used before the local kubeconfig exists and before the tunnel is open, which
    is why it goes over the bastion rather than through kubectl().
    """
    return remote(
        node,
        "sudo /var/lib/rancher/rke2/bin/kubectl --kubeconfig "
        f"/etc/rancher/rke2/rke2.yaml {args} 2>/dev/null || true",
        check=check,
    )


def wait_for_registration(node, cfg: Config, attempts: int = 45,
                          deadline: int = REGISTRATION_DEADLINE) -> None:
    """Every node in Config must appear in `get nodes`. Fatal if they do not.

    Counting was not enough on its own: `wc -l` reaching 5 says five objects
    exist, not that they are the five this script configured. Names are
    compared instead, so a node that registered under its IPv6 management
    address rather than its FABNetv4 one is caught here rather than surfacing
    later as a pod that will not schedule.
    """
    info(f"waiting for all {len(cfg.nodes)} nodes to register")
    expected = {n.name for n in cfg.nodes}
    seen: set[str] = set()
    started = time.monotonic()
    for _ in range(attempts):
        time.sleep(10)
        out = cp_kubectl(node, "get nodes --no-headers -o custom-columns=:.metadata.name")
        seen = {line.strip() for line in out.splitlines() if line.strip()}
        if expected <= seen:
            ok(f"{len(seen)} nodes registered")
            return
        if time.monotonic() - started > deadline:
            break

    missing = sorted(expected - seen)
    waited = int(time.monotonic() - started)
    die(
        f"{len(missing)} of {len(cfg.nodes)} nodes never registered after "
        f"{waited}s: {', '.join(missing)}",
        f"Registered: {', '.join(sorted(seen)) or '(none)'}\n\n"
        + "\n".join(
            f"  journalctl -u rke2-agent -n 50     on {name}" for name in missing
        )
        + "\n\nThe cluster is incomplete, so nothing was deployed onto it."
        " Workloads\npinned to a missing node's tier would sit Pending"
        " indefinitely with no\nother symptom. Fix the agents, then:\n\n"
        "    python deploy/fabric/fleetctl.py up --only rke2",
    )


def assert_tier_labels(node, cfg: Config) -> None:
    """Every node must carry the tier label the overlay's nodeSelectors use.

    deploy/k8s/overlays/fabric/placement.yaml is entirely label-driven, so a
    node that came up without its label leaves its workloads Pending with no
    other symptom -- and this script already printed the table that shows it
    without ever comparing a value in it.
    """
    stage("checking tier labels")
    out = cp_kubectl(
        node,
        "get nodes --no-headers "
        "-o custom-columns=:.metadata.name,:.metadata.labels.tier",
    )
    actual: dict[str, str] = {}
    for line in out.splitlines():
        fields = line.split()
        if len(fields) >= 2:
            actual[fields[0]] = fields[1]
        elif len(fields) == 1:
            actual[fields[0]] = "<none>"

    wrong = [
        f"  {n.name:9s} wants tier={n.tier:9s} has {actual.get(n.name, '<missing>')}"
        for n in cfg.nodes
        if actual.get(n.name) != n.tier
    ]
    if wrong:
        die(
            f"{len(wrong)} node(s) do not carry the tier label the overlay needs",
            "\n".join(wrong)
            + "\n\nEvery workload in deploy/k8s/overlays/fabric/placement.yaml is"
            " pinned with\nnodeSelector tier=..., so these pods would stay"
            " Pending forever. The label\nis set by node-label in"
            " /etc/rancher/rke2/config.yaml -- check that file on\nthe node,"
            " then `up --only rke2`. A label can also be set by hand:\n\n"
            "    kubectl label node <name> tier=<tier> --overwrite",
        )
    for n in cfg.nodes:
        ok(f"{n.name:9s} tier={n.tier}")


def fetch_kubeconfig(node, control_addr: str) -> None:
    """Pull cp-1's kubeconfig and point it at a local tunnel.

    RKE2 writes the file with server: https://127.0.0.1:6443, which is exactly
    what an SSH tunnel wants -- so this is kept as-is and `tunnel` provides the
    other end.
    """
    stage("fetching kubeconfig")
    raw = remote(node, "sudo cat /etc/rancher/rke2/rke2.yaml")
    if "clusters:" not in raw:
        die("cp-1 did not return a usable kubeconfig")
    write_private_file(KUBECONFIG, raw)
    restrict_to_current_user(KUBECONFIG)
    ok(f"wrote {KUBECONFIG.relative_to(ROOT)} (gitignored, 0600)")
    info(f"it points at 127.0.0.1:6443 -- open the tunnel below, or use "
         f"`fleetctl.py tunnel`")
    info(f"cluster API is also at {control_addr}:6443 inside FABRIC")


# --------------------------------------------------------------------------- #
# Stage: the application
# --------------------------------------------------------------------------- #


def kubectl(args: list[str], check: bool = True, quiet: bool = False,
            stdin: str | None = None, timeout: int = KUBECTL_TIMEOUT,
            request_timeout: str | None = KUBECTL_REQUEST_TIMEOUT
            ) -> subprocess.CompletedProcess:
    """Run kubectl against the fetched kubeconfig, bounded at both levels.

    Two separate clocks, because one is not enough. --request-timeout bounds a
    single API request (kubectl's own default is 0, i.e. forever, so a tunnel
    that dropped mid-apply hangs with no output); `timeout` bounds the whole
    process, which is what catches a kubectl that is retrying rather than
    waiting. Pass request_timeout=None for the watch-based verbs -- `rollout
    status` holds one long request open by design and a per-request bound would
    cut it off and call a healthy rollout a failure.
    """
    env = {**os.environ, "KUBECONFIG": str(KUBECONFIG)}
    extra = [f"--request-timeout={request_timeout}"] if request_timeout else []
    cmd = ["kubectl", *args, *extra]
    if not quiet:
        info(f"$ kubectl {' '.join(args)}")
    try:
        return subprocess.run(
            cmd, env=env, check=check, text=True, input=stdin,
            capture_output=quiet, timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        die(
            f"kubectl timed out after {timeout}s: kubectl {' '.join(args)}",
            "The kubeconfig points at 127.0.0.1:6443, so this needs the SSH"
            " tunnel\nopen. If it was open, the tunnel may have dropped"
            " mid-command.",
        )


def wait_for_api() -> None:
    info("waiting for the API server through the tunnel")
    for _ in range(30):
        result = kubectl(["version", "-o", "json"], check=False, quiet=True)
        if result.returncode == 0:
            ok("API reachable")
            return
        time.sleep(4)
    die(
        "cannot reach the cluster API",
        "The kubeconfig points at 127.0.0.1:6443, so an SSH tunnel has to be"
        " open. Start one with:\n\n"
        "    python deploy/fabric/fleetctl.py tunnel\n\n"
        "and leave it running in another terminal, then re-run with"
        " --only deps,app",
    )


def install_deps() -> None:
    """cert-manager, the CSI driver and KEDA.

    Delegates to ./fc.sh k8s-deps so the pinned versions live in exactly one
    place. RKE2 already ships metrics-server, local-path and ingress-nginx, and
    fc.sh skips those when the overlay is `fabric`.
    """
    stage("installing cluster dependencies")
    env = {
        **os.environ,
        # as_posix() rather than str(): kubectl is native and accepts either,
        # but a backslash path reaches bash as escape sequences.
        "KUBECONFIG": KUBECONFIG.as_posix(),
        "K8S_OVERLAY": "fabric",
    }
    # "fc.sh", relative to cwd, and not an absolute path of any shape. A bash
    # spawned from Python inherits no MSYS environment, so it resolves "/c/..."
    # against its own install root and reads "C:/..." as a *relative* path
    # beginning with a directory named "C:". Both report
    # "No such file or directory" for a file that is plainly there. Relative to
    # cwd sidesteps the whole question.
    try:
        result = subprocess.run(
            [find_bash(), "fc.sh", "k8s-deps"], env=env, cwd=ROOT,
            timeout=DEPS_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        die(
            f"./fc.sh k8s-deps did not finish within {DEPS_TIMEOUT}s",
            "It pulls and waits on three Helm charts through the tunnel, so"
            " this\nis usually the tunnel rather than the charts. Re-run with"
            " --only deps,app.",
        )
    if result.returncode != 0:
        die("./fc.sh k8s-deps failed -- see the output above")
    ok("cert-manager, csi-driver and KEDA installed")


def ensure_db_secret() -> None:
    """Create the fleet-db Secret with a generated password, once.

    Created imperatively rather than sealed, because this script already holds
    cluster access and a generated password never has to touch disk. If you
    want the manifests reproducible from the repository alone, seal it instead
    and uncomment the entry in the overlay -- see the overlay's README.
    """
    existing = kubectl(
        ["-n", "fleet", "get", "secret", "fleet-db", "-o", "name"],
        check=False, quiet=True,
    )
    if existing.returncode == 0:
        ok("fleet-db secret already present, leaving it alone")
        return

    kubectl(["create", "namespace", "fleet"], check=False, quiet=True)
    password = secrets.token_urlsafe(24)
    # Registered before it reaches an argv. The password is passed on the
    # kubectl command line below, so if that call ever exits nonzero the
    # CalledProcessError's text carries the whole argv -- and that text is
    # printed by the generic handler, not by a site that knew to redact it.
    # The argv exposure itself is C-028 and is not fixed here; this is the
    # one-line defence that stops it reaching an error message.
    register_secret(password)
    kubectl(
        [
            "-n", "fleet", "create", "secret", "generic", "fleet-db",
            "--from-literal=POSTGRES_USER=fleet",
            f"--from-literal=POSTGRES_PASSWORD={password}",
            "--from-literal=POSTGRES_DB=fleet",
        ],
        quiet=True,
    )
    ok("generated the fleet-db secret (password not written to disk)")


def resolve_image_tag(cfg: Config) -> str:
    """The tag the overlay's five images are pulled at.

    `dev` was never a resolvable tag: ./fc.sh k8s-build tags it locally and
    k8s-load side-loads it into *kind*, while CI publishes only
    type=sha,format=long, type=ref,event=tag and latest. On FABRIC the nodes
    have nothing pre-loaded, so all five workloads ImagePullBackOff on a
    manifest-unknown tag -- and with no rollout check the run still printed
    `==> done` and exited 0.

    So the default is the one tag CI does publish for the commit in the working
    tree: sha-<full 40-char sha>, which is what docker/metadata-action emits for
    type=sha,format=long. --image-tag overrides it for a tagged release or a
    locally pushed tag.
    """
    if cfg.image_tag:
        return cfg.image_tag
    result = local(
        ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True, capture_output=True,
        check=False,
    )
    sha = (result.stdout or "").strip()
    if result.returncode != 0 or len(sha) != 40:
        die(
            "could not determine an image tag from git",
            "`git rev-parse HEAD` did not return a commit sha, so there is no"
            " way\nto know which images CI published. Pass one explicitly:\n\n"
            "    --image-tag sha-<full-sha>   (what CI publishes)\n"
            "    --image-tag latest           (main's most recent build)",
        )
    return f"sha-{sha}"


def render_overlay(edge_addr: str, node_cidr: str, image_tag: str) -> str:
    """Render the fabric overlay with the discovered site values substituted.

    The placeholders are replaced here rather than edited into site.yaml so the
    committed file stays a template, and -- more importantly -- so the two
    values come from the live slice. Typing edge-1's address by hand is how you
    get a cluster that passes every health check and refuses every handshake.

    A missing placeholder is fatal. site.yaml and the overlay's README both
    promise exactly that ("they are invalid on purpose so an unfilled one fails
    at kubectl apply naming the field"), and the previous warn-then-apply
    defeated the invariant the whole discovery design exists to enforce: a
    hand-edited site.yaml carrying a stale address printed one yellow line in a
    30-minute scroll and then deployed.
    """
    for label, value, parse in (
        ("edge-1's address", edge_addr, ipaddress.ip_address),
        ("the FABNetv4 subnet", node_cidr, ipaddress.ip_network),
    ):
        try:
            parse(value)
        except ValueError as exc:
            die(
                f"{label} is not usable: {value!r}",
                f"{exc}\n\nThis is read off the slice, so an empty or malformed"
                " value means\nconfigure_network did not get a real address."
                " Re-run `up --only slice`,\nor `status` to see where the slice"
                " stands.",
            )

    overlay = ROOT / "deploy" / "k8s" / "overlays" / "fabric"
    try:
        result = subprocess.run(
            [
                "kubectl", "kustomize",
                "--load-restrictor", "LoadRestrictionsNone",
                str(overlay),
            ],
            cwd=ROOT, text=True, capture_output=True, timeout=KUSTOMIZE_TIMEOUT,
        )
    except subprocess.TimeoutExpired:
        die(f"`kubectl kustomize` did not finish within {KUSTOMIZE_TIMEOUT}s")
    if result.returncode != 0:
        die(f"rendering the overlay failed:\n{result.stderr}")

    rendered = result.stdout
    substitutions = (
        ("EDGE1_ADDR", edge_addr),
        ("NODE_CIDR", node_cidr),
        ("IMAGE_TAG", image_tag),
    )
    for placeholder, value in substitutions:
        if placeholder not in rendered:
            die(
                f"{placeholder} is not present in the rendered overlay",
                "deploy/k8s/overlays/fabric is a template: the placeholders are"
                " invalid\non purpose so that an unfilled one cannot reach the"
                " cluster. One that\nhas gone missing means the file was edited"
                " by hand, and the value now\nbaked in is whatever was true for"
                " some earlier slice -- which deploys\nclean and refuses every"
                " handshake.\n\n"
                f"Restore the {placeholder} placeholder in"
                " deploy/k8s/overlays/fabric.",
            )
        rendered = rendered.replace(placeholder, value)

    for placeholder, _ in substitutions:
        if placeholder in rendered:
            die(f"{placeholder} survived substitution in the rendered overlay")
    return rendered


def wait_for_ingressclass(attempts: int = 12) -> None:
    """Assert the `nginx` IngressClass exists. C-021: this is a silent failure.

    fc.sh already documents it in prose and never checks: "If that ever stops
    happening, nothing here fails: the Grafana Ingress is created, no controller
    claims it because no class matches, and 30080 serves nothing with no error
    anywhere. Check `kubectl get ingressclass` before debugging Grafana."

    Polled rather than asserted once, because RKE2's helm-controller needs a
    moment to re-render rke2-ingress-nginx after the NodePort HelmChartConfig is
    applied.
    """
    stage("checking the nginx IngressClass")
    for attempt in range(attempts):
        result = kubectl(["get", "ingressclass", "nginx", "-o", "name"],
                         check=False, quiet=True)
        if result.returncode == 0:
            ok(f"IngressClass nginx present (after {attempt * 10}s)")
            return
        time.sleep(10)
    listing = kubectl(["get", "ingressclass"], check=False, quiet=True)
    die(
        "no IngressClass named 'nginx' exists",
        "The only Ingress in this project asks for ingressClassName: nginx."
        " Without\nthat class nothing fails loudly -- the Ingress is created,"
        " no controller\nclaims it, and 30080 serves nothing with no error"
        " anywhere.\n\n"
        f"IngressClasses present:\n{(listing.stdout or '(none)').strip()}\n\n"
        "RKE2 v1.36 deploys traefik by default and writes"
        " rke2-ingress-nginx.yaml as a\ndisabled stub, so this usually means"
        " the server's `ingress-controller:`\nsetting did not take. Check"
        " /etc/rancher/rke2/config.yaml on cp-1, then\n`kubectl -n kube-system"
        " get helmchart,helmchartconfig`.",
    )


# Every workload the fabric overlay creates, by kind/name. Listed rather than
# discovered so that a Deployment which failed to apply at all is a failure
# here, not an empty loop that passes.
ROLLOUT_TARGETS = (
    # The data tier first: everything else crash-loops on a NATS or Postgres
    # timeout, so reporting those as the failure buries the cause.
    "statefulset/nats",
    "statefulset/timescaledb",
    "deployment/ingest",
    "deployment/processor",
    "deployment/fleet-api",
    "deployment/web-ui",
    "deployment/grafana",
    # A StatefulSet, not a Deployment -- the sims hold per-vehicle identity, so
    # the ordinal is what picks the client certificate.
    "statefulset/sim-car",
)


# Container waiting reasons that no amount of waiting will clear. Each needs an
# operator, so blocking on `rollout status` for five minutes apiece to rediscover
# them wastes the one thing a 30-minute provisioning run has least of.
#
# ImagePullBackOff is not hypothetical here: a brand-new GHCR package publishes
# PRIVATE by default and the nodes pull anonymously, which is the known way this
# exact pipeline stalls on a first deploy (C-001).
TERMINAL_WAITING_REASONS = (
    "ImagePullBackOff",
    "ErrImagePull",
    "InvalidImageName",
    "ImageInspectError",
    "RegistryUnavailable",
    # Safe to treat as terminal here: all 21 secretKeyRef sites reference
    # fleet-db, which ensure_db_secret creates before the apply, so this means a
    # genuinely absent key rather than an ordering race.
    "CreateContainerConfigError",
)

# NOT terminal, and consulted only after a rollout has spent its full budget.
#
# CrashLoopBackOff is a backoff *delay*, not a verdict: the kubelet waits
# 10s, 20s, 40s ... up to 300s between restarts, so a pod reported in this state
# at time T may well succeed at T+40. No restartCount threshold separates the
# two cases either -- "crashed five times waiting for initdb and will succeed on
# the sixth" and "will crash forever" produce the same number.
#
# On this cluster the false positive is the *normal* path, not an edge case.
# stream-processor opens its pool with `await pool.open(wait=True, timeout=60)`
# (services/stream-processor/app/main.py:371), unguarded, and the overlay has no
# init containers -- verified, the render contains zero. On FABRIC,
# timescaledb's image pull plus initdb routinely exceeds that 60 s, so the
# processor crash-loops on a *healthy* first boot. A namespace-wide sweep
# running before each of the eight waits lands 60-180 s in, which is exactly
# when it is deepest in backoff -- so checking this up front would abort a
# cluster that `kubectl rollout status` would have ridden out. The ordering of
# ROLLOUT_TARGETS does not help: the data tier being Ready is precisely when the
# processor is working through the restarts it already accumulated.
#
# The only sound signal is that a rollout had its whole ROLLOUT_TIMEOUT and
# still did not converge. That is the post-timeout re-check, and it costs one
# 300 s wait to keep C-007's diagnosis intact.
BACKOFF_WAITING_REASONS = ("CrashLoopBackOff",)


def terminal_pod_failures(include_backoff: bool = False) -> list[str]:
    """Pods stuck in a state that waiting cannot fix, as display strings.

    `include_backoff` adds CrashLoopBackOff and must only be set once a rollout
    has already exhausted its timeout -- see BACKOFF_WAITING_REASONS.

    Read from `-o json` rather than a go-template: `containerStatuses` is absent
    on a pod that has not been scheduled yet, and a template that ranges over a
    missing field fails the whole call rather than skipping the pod.
    """
    reasons = TERMINAL_WAITING_REASONS
    if include_backoff:
        reasons = reasons + BACKOFF_WAITING_REASONS

    result = kubectl(["-n", "fleet", "get", "pods", "-o", "json"],
                     check=False, quiet=True)
    if result.returncode != 0:
        return []
    try:
        payload = json.loads(result.stdout or "{}")
    except ValueError:
        return []

    stuck: list[str] = []
    for pod in payload.get("items") or []:
        name = (pod.get("metadata") or {}).get("name", "?")
        status = pod.get("status") or {}
        for key in ("initContainerStatuses", "containerStatuses"):
            for container in status.get(key) or []:
                waiting = (container.get("state") or {}).get("waiting") or {}
                reason = waiting.get("reason")
                if reason in reasons:
                    detail = (waiting.get("message") or "").strip()
                    line = f"  {name} ({container.get('name', '?')}): {reason}"
                    restarts = container.get("restartCount")
                    if restarts:
                        line += f"  [{restarts} restarts]"
                    if detail:
                        line += f"\n      {detail[:200]}"
                    stuck.append(line)
    return stuck


def verify_rollout() -> None:
    """Wait for every workload, then fail on anything not Running.

    Without this the apply returned, `ok("manifests applied")` printed, and the
    exit status was 0 whether every pod was Running or every pod was
    ImagePullBackOff (C-001), Pending on a missing tier label (C-005) or
    CrashLoopBackOff on a stale database password (C-007). A 30-minute
    provisioning run that ends in `==> done` over a dead cluster sends the
    operator looking at the wrong layer entirely.

    Two things stop this from taking 25 minutes to say "nothing works". A
    terminal container state is checked before each wait and short-circuits the
    rest, and the first rollout failure breaks the loop -- the remaining seven
    would each burn another 300 s to report the same cause. ROLLOUT_TIMEOUT
    stays the ceiling for a rollout that is genuinely slow but progressing,
    which is the case this must not fail.
    """
    stage("waiting for the workloads to roll out")
    failed: list[str] = []
    terminal: list[str] = []
    for target in ROLLOUT_TARGETS:
        terminal = terminal_pod_failures()
        if terminal:
            # Nothing is going to change by waiting, and the reason is already
            # known -- exactly C-004's "the information was on screen at second
            # zero" in a different layer.
            warn("a pod is in a state waiting cannot fix; not waiting further")
            break
        result = kubectl(
            ["-n", "fleet", "rollout", "status", target,
             f"--timeout={ROLLOUT_TIMEOUT}"],
            check=False, timeout=ROLLOUT_WALL_TIMEOUT,
            # A watch, so no per-request bound -- see kubectl().
            request_timeout=None,
        )
        if result.returncode != 0:
            failed.append(target)
            warn(f"{target} did not roll out within {ROLLOUT_TIMEOUT}")
            break
        ok(f"{target} rolled out")

    if failed and not terminal:
        # One target spent its whole ROLLOUT_TIMEOUT and still did not
        # converge, so CrashLoopBackOff is finally meaningful here -- the pod
        # has had longer than a full backoff cycle to recover and has not. This
        # is the only place it is consulted; see BACKOFF_WAITING_REASONS for
        # why checking it before the wait would abort healthy first boots.
        terminal = terminal_pod_failures(include_backoff=True)

    # Succeeded is excluded as well as Running. The migrate Job and the
    # pg-backup CronJob both leave completed pods behind, and a bare
    # status.phase!=Running reports those as stuck -- which would make this
    # check fail every single time on a perfectly healthy cluster.
    pending = kubectl(
        ["-n", "fleet", "get", "pods", "-o", "wide",
         "--field-selector=status.phase!=Running,status.phase!=Succeeded"],
        check=False, quiet=True,
    )
    stuck = (pending.stdout or "").strip()
    # kubectl prints a "No resources found" notice on stderr and nothing on
    # stdout when the selector matches nothing, which is the healthy case.
    if not failed and not terminal and not stuck:
        ok("every workload is rolled out and every pod is Running")
        return

    detail = ""
    if terminal:
        # First, because it is the only section that names a cause rather than
        # a symptom.
        detail += "Stuck in a state waiting cannot fix:\n"
        detail += "\n".join(terminal) + "\n\n"
    if failed:
        detail += ("Did not roll out:\n"
                   + "\n".join(f"  {f}" for f in failed) + "\n\n")
        # Be explicit that the run stopped early, so the absence of the other
        # targets is not read as their having passed.
        remaining = ROLLOUT_TARGETS[ROLLOUT_TARGETS.index(failed[-1]) + 1:]
        if remaining:
            detail += ("Not waited for, because the failure above would repeat"
                       " for each:\n"
                       + "\n".join(f"  {t}" for t in remaining) + "\n\n")
    elif terminal:
        detail += ("No rollout was waited for: the state above cannot clear on"
                   " its own.\n\n")
    if stuck:
        detail += f"Pods not Running:\n{textwrap.indent(stuck, '  ')}\n\n"
    die(
        "the manifests applied but the cluster did not come up",
        detail
        + "Next step, in order of likelihood:\n"
        "  kubectl -n fleet describe pod <name>      # ImagePullBackOff?\n"
        "  kubectl -n fleet logs <name> --previous   # CrashLoopBackOff?\n"
        "  kubectl get nodes -L tier                 # Pending on a tier label?\n\n"
        "ImagePullBackOff with a 401 against ghcr.io is the common one on a"
        " first\ndeploy: newly created GHCR packages are PRIVATE by default."
        " See the\n'First deploy' section of deploy/fabric/README.md.",
    )


def deploy_app(edge_addr: str, node_cidr: str, image_tag: str) -> None:
    stage("deploying FleetController")
    info(f"edge-1 = {edge_addr}   FABNetv4 subnet = {node_cidr}")
    info(f"images at tag {image_tag}")

    # kube-system, so it cannot be part of the namespaced overlay.
    kubectl([
        "apply", "-f",
        str(ROOT / "deploy/k8s/overlays/fabric/ingress-nginx-nodeport.yaml"),
    ])

    ensure_db_secret()

    # A Job's spec is immutable; adding a migration moves the generated
    # ConfigMap's name and the apply would fail with "field is immutable".
    kubectl(["-n", "fleet", "delete", "job", "migrate", "--ignore-not-found"])

    # The Ingress moved out of grafana.yaml and was renamed grafana -> fleet
    # when it grew the /api and / routes. kubectl prunes nothing, so on a
    # cluster that ran the older manifests both exist for an instant -- and
    # ingress-nginx's admission webhook rejects the *whole apply* with
    #   host "_" and path "/grafana" is already defined in ingress fleet/grafana
    # rather than merely tolerating the overlap. Deleting first is not tidying.
    kubectl(["-n", "fleet", "delete", "ingress", "grafana", "--ignore-not-found"])

    manifests = render_overlay(edge_addr, node_cidr, image_tag)
    kubectl(["apply", "-f", "-"], stdin=manifests)
    ok("manifests applied")

    # Applied, not deployed. Everything from here to the end of the function is
    # the difference between those two words.
    wait_for_ingressclass()
    verify_rollout()

    info("inspect it with:")
    info("  KUBECONFIG=deploy/fabric/kubeconfig ./fc.sh k8s-status")


# --------------------------------------------------------------------------- #
# Subcommands
# --------------------------------------------------------------------------- #


# The stages of `up`, in execution order, with the one-line description the
# --help epilog prints. One definition, used for both -- they were previously
# two independent copies, with the only list of valid names living in prose.
STAGES: tuple[tuple[str, str], ...] = (
    ("slice", "create the 5 VMs and the FABNetv4 network"),
    ("rke2", "install the server and four agents, set tier labels"),
    ("kubeconfig", "fetch cp-1's kubeconfig to deploy/fabric/kubeconfig"),
    ("deps", "cert-manager, cert-manager-csi-driver, KEDA"),
    ("app", "render the fabric overlay and apply it"),
)
STAGE_NAMES = tuple(name for name, _ in STAGES)


def parse_only(raw: str | None) -> set[str] | None:
    """Validate --only against STAGE_NAMES. None means "every stage".

    Unvalidated, a typo silently ran nothing and still exited 0 printing
    `done` -- and `--only` is the documented recovery mechanism for "when one
    step fails and the rest are already done", so a silent no-op that claims
    success lands at exactly the worst moment. `--only rke-2`, `--only RKE2`
    and `--only "slice, rke2"` (the space survives the split) all passed
    argparse before this.
    """
    if raw is None:
        return None
    wanted = [token.strip() for token in raw.split(",")]
    wanted = [token for token in wanted if token]
    if not wanted:
        die("--only was given no stage names",
            f"Valid stages: {', '.join(STAGE_NAMES)}")
    unknown = [token for token in wanted if token not in STAGE_NAMES]
    if unknown:
        die(
            f"--only: unknown stage(s) {', '.join(repr(u) for u in unknown)}",
            f"Valid stages, in order: {', '.join(STAGE_NAMES)}\n\n"
            "Names are case-sensitive. Separate several with commas and no"
            " spaces,\ne.g. --only deps,app",
        )
    return set(wanted)


def cmd_check(cfg: Config, _args) -> None:
    stage("local prerequisites")
    check_local()

    stage("talking to FABRIC (read-only)")
    fablib = connect(cfg)
    fablib.show_config()

    cores, ram, disk = cfg.total()
    info(f"this slice would request {cores} cores / {ram}GB RAM / {disk}GB disk")
    check_project_limits(fablib, cfg)
    site = pick_site(fablib, cfg)
    ok(f"site with capacity: {site}")

    existing = find_slice(fablib, cfg.slice_name)
    if existing is None:
        info(f"no slice named '{cfg.slice_name}' yet -- `up` would create it")
    else:
        ok(f"slice '{cfg.slice_name}' exists, state {existing.get_state()}")

    stage("nothing was created")
    info("if that all looks right:  python deploy/fabric/fleetctl.py up")


def slice_was_submitted(slice_) -> bool:
    """True when fablib holds a server-side slice object for this slice.

    This is the same condition fablib's own `Slice.delete()` guards on --
    `if not self.sm_slice: self.topology = None; return` -- and `sm_slice` is
    populated by `update()`, which `submit()` calls only *after*
    `orchestrator.create()` has returned. `get_state()` returns `self.sm_slice
    .state` when that object exists and falls off the end returning None when it
    does not, so it reads the same flag through the public API.

    Two things turn on it, and they pull in opposite directions:

      * `delete()` is a **silent no-op** when it is False -- it raises nothing
        and reports nothing -- so a success message after calling it is a lie.
      * the create request may *already* be with the orchestrator even so. The
        window is the duration of one POST, and an interrupt inside it leaves
        five VMs provisioning server-side that fablib cannot see yet.

    So False does not mean "nothing was created". It means "fablib cannot act on
    this, and only a fresh lookup by name can tell you what exists."
    """
    try:
        return slice_.get_state() is not None
    except Exception:  # noqa: BLE001 - fablib raises bare Exceptions
        # Unknown. Assume the expensive case: claiming nothing was submitted is
        # the one answer that could talk an operator out of checking.
        return True


def slice_failure_report(slice_, cfg: Config) -> str:
    """What the operator needs to know about a slice a run just abandoned.

    Everything from slice_.submit() onward is a one-way door: the slice and its
    VMs are alive on the testbed, holding project quota, until the lease
    expires. The previous behaviour printed "The slice may be half-built;
    `status` will say" -- honest, but it named no command, said nothing about
    the lease, and did not mention `destroy`. This is the most expensive gap in
    the file in literal quota terms.

    The two cases are reported differently. Asserting "its VMs are running and
    holding your project's quota" about a slice that was never submitted is
    false, and the inverse error -- staying quiet about a create request that is
    already with the orchestrator -- is how the quota leak happens. Neither is
    guessed: both are keyed off the same flag `delete()` itself checks.

    Every read here is defended individually: this runs on the failure path, and
    a traceback *inside the error handler* would replace the one piece of
    information that is left.
    """
    submitted = slice_was_submitted(slice_)

    if submitted:
        lines = [f"slice '{cfg.slice_name}' still exists on the testbed."]
    else:
        lines = [f"slice '{cfg.slice_name}' was being created and was never"
                 " confirmed."]
    try:
        lines.append(f"  state      {slice_.get_state()}")
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        lines.append(f"  state      (could not read: {exc})")
    try:
        lines.append(f"  lease ends {slice_.get_lease_end()}")
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        lines.append(f"  lease ends (could not read: {exc})")

    if submitted:
        lines += [
            "",
            "Its VMs are running and holding your project's quota. Either carry",
            "on from where this stopped:",
            "",
            "    python deploy/fabric/fleetctl.py status",
            "    python deploy/fabric/fleetctl.py up --only <stage>",
            "",
            "or delete it:",
            "",
            "    python deploy/fabric/fleetctl.py destroy",
        ]
    else:
        lines += [
            "",
            "A state of None means fablib never got a confirmed slice back, so",
            "it cannot act on this object -- but the create request may already",
            "be with the orchestrator, in which case five VMs are being built",
            "right now and will hold quota for the whole lease. Check, do not",
            "assume:",
            "",
            "    python deploy/fabric/fleetctl.py status     # resolves by name",
            "    python deploy/fabric/fleetctl.py destroy    # if it is there",
            "",
            "`status` and `destroy` look the slice up by name, so they see it as",
            "soon as the orchestrator registers it. This object does not.",
        ]
    return "\n".join(lines)


MANUAL_DESTROY = "python deploy/fabric/fleetctl.py destroy"


def destroy_on_error(fablib, slice_, cfg: Config) -> None:
    """Delete the slice, then prove it is gone before saying so.

    The success line is the dangerous part, not the delete. `Slice.delete()`
    returns silently without calling the orchestrator when `sm_slice` is unset,
    so on the one path that matters most -- an interrupt inside
    `orchestrator.create()`, with five VMs already being provisioned
    server-side -- the old code deleted nothing and printed `ok deleted slice`
    as the **last** line the operator read. Having been told it was gone, they
    would not run `destroy`, and the slice held quota for the full 14-day lease
    this batch had just correctly started requesting. The cleanup path
    re-created the exact leak C-008 exists to close.

    So: refuse to call delete at all when fablib cannot act, and otherwise
    re-resolve by name afterwards and only claim success if the lookup comes
    back empty. Never report success on the strength of delete() having
    returned.
    """
    if not slice_was_submitted(slice_):
        warn("fablib has no confirmed slice object, so it cannot delete this")
        warn("one -- nothing was deleted and no request was sent.")
        info("")
        info("This is not the same as nothing having been created: the create")
        info("request may already be with the orchestrator. Resolve it by name")
        info("instead, which this object cannot do:")
        info("")
        info(f"    {MANUAL_DESTROY}")
        return

    try:
        slice_.delete()
    except BaseException as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        warn(f"could not delete the slice: {exc}")
        info(f"Delete it by hand:  {MANUAL_DESTROY}")
        return

    # Verify, do not assume. delete() returning is not evidence.
    try:
        remaining = find_slice(fablib, cfg.slice_name)
    except BaseException as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        warn(f"deleted the slice, but could not confirm it is gone: {exc}")
        info(f"Check with:  {MANUAL_DESTROY}")
        return

    if remaining is None:
        ok(f"deleted slice '{cfg.slice_name}' (confirmed gone)")
    else:
        warn(f"delete was issued but slice '{cfg.slice_name}' is still visible")
        try:
            warn(f"its state is {remaining.get_state()}")
        except BaseException:  # noqa: BLE001
            pass
        info("")
        info("A slice can sit in Closing for a while, so this may resolve on")
        info("its own -- but do not assume it did. Check, and delete it again")
        info("if it is still there:")
        info("")
        info("    python deploy/fabric/fleetctl.py status")
        info(f"    {MANUAL_DESTROY}")


def cmd_up(cfg: Config, args) -> None:
    only = parse_only(args.only)

    def should(name: str) -> bool:
        return only is None or name in only

    check_local()
    fablib = connect(cfg)

    # Mutable, because it has to be writable from build_slice's callback: the
    # slice has to be known to the handler below from the moment it exists as an
    # object, not from the moment build_slice returns. See build_slice.
    #
    # `created_here` gates --destroy-on-error. Only a slice *this* invocation
    # created is ever a candidate; adopting an existing slice and then deleting
    # it because a later stage failed would be unforgivable.
    found: dict = {"slice": None, "created_here": False}

    def record(slice_, created_here: bool) -> None:
        found["slice"] = slice_
        found["created_here"] = created_here

    try:
        if should("slice"):
            slice_ = build_slice(fablib, cfg, on_create=record)
        else:
            slice_ = find_slice(fablib, cfg.slice_name)
            record(slice_, False)
        if slice_ is None:
            die(f"no slice named '{cfg.slice_name}'",
                "Run without --only to create it.")
        _provision(cfg, args, slice_, should)
    except BaseException:
        # BaseException, not Exception: KeyboardInterrupt is the single most
        # likely way out of a 30-minute run, it derives from BaseException, and
        # fablib's own `except Exception` handlers therefore do not swallow it.
        slice_ = found["slice"]
        if slice_ is None:
            # Nothing was ever created -- a bad --only, a missing slice, or a
            # credential problem. There is nothing to report or clean up.
            raise
        print()
        if slice_was_submitted(slice_):
            warn("the run did not finish -- the slice was left in place")
        else:
            # "Left in place" would be an assertion about something fablib
            # cannot see. The report below says what is actually known.
            warn("the run did not finish while the slice was being created")
        print(textwrap.indent(slice_failure_report(slice_, cfg), "      "),
              file=sys.stderr)
        if getattr(args, "destroy_on_error", False) and found["created_here"]:
            print()
            warn("--destroy-on-error was given and this run created the slice")
            destroy_on_error(fablib, slice_, cfg)
        elif getattr(args, "destroy_on_error", False):
            info("--destroy-on-error was given, but this run did not create the")
            info("slice, so it has been left alone. Use `destroy` if you meant to.")
        raise


def _provision(cfg: Config, args, slice_, should) -> None:
    """The body of `up`, from an existing slice object onward.

    Split out so cmd_up's try/except wraps every one of the fourteen paths from
    here to process exit without indenting the whole stage sequence.
    """
    if should("slice"):
        stage("waiting for SSH on every node")
        slice_.wait_ssh(progress=True)
        slice_.post_boot_config()
        ok("all nodes reachable")

    addresses, node_cidr = configure_network(slice_, cfg)
    control_addr = addresses[cfg.control.name]
    edge_addr = addresses["edge-1"]

    by_name = {n.get_name(): n for n in slice_.get_nodes()}

    if should("rke2"):
        # Before RKE2, not after: the service-CIDR route is what lets canal
        # bootstrap at all, and a node without it joins and then sits NotReady.
        stage("IPv4 routes for the cluster networks")
        gateway = str(slice_.get_network(name=cfg.network_name).get_gateway())
        for node_cfg in cfg.nodes:
            configure_node_routes(
                by_name[node_cfg.name], addresses[node_cfg.name], gateway
            )

        token = install_server(by_name[cfg.control.name], cfg, control_addr)

        # Before the agents join: canal rolls out as a DaemonSet, and pinning
        # the interface up front saves every node a crash-loop.
        ifaces = {
            n.name: fabnet_iface(by_name[n.name], addresses[n.name])
            for n in cfg.nodes
        }
        distinct = set(ifaces.values())
        if len(distinct) != 1 or not distinct.pop():
            die(
                "nodes disagree about which interface carries FABNetv4",
                "\n".join(f"{k:9s} {v or '(none)'}" for k, v in ifaces.items())
                + "\n\ncanal takes a single interface name for the whole"
                "\ncluster, so these have to match.",
            )
        configure_cni(by_name[cfg.control.name], ifaces[cfg.control.name])

        stage("installing RKE2 agents")
        failures: list[str] = []
        for node_cfg in cfg.agents:
            problem = install_agent(
                by_name[node_cfg.name], node_cfg.tier, cfg, control_addr, token,
                node_ip=addresses[node_cfg.name],
            )
            if problem:
                warn(problem)
                failures.append(problem)
        if failures:
            # Fatal, and every failure at once. Carrying on past this deployed
            # onto a partial cluster: if state-1 never joins, nats-0 and
            # timescaledb-0 stay Pending on nodeSelector tier=state forever and
            # the only visible symptom is ingest-api crash-looping on a NATS
            # timeout -- two stages and several minutes away from the cause.
            die(
                f"{len(failures)} of {len(cfg.agents)} RKE2 agents did not start",
                "\n".join(failures)
                + "\n\nRun each of those on the node itself. The cluster is"
                " incomplete, so\nnothing was deployed onto it. Once the"
                " agents are up:\n\n"
                "    python deploy/fabric/fleetctl.py up --only rke2",
            )

        cp = by_name[cfg.control.name]
        wait_for_registration(cp, cfg)
        assert_tier_labels(cp, cfg)

    if should("kubeconfig") or should("rke2"):
        fetch_kubeconfig(by_name[cfg.control.name], control_addr)

    if should("deps") or should("app"):
        print()
        warn("the steps below need the SSH tunnel open, in another terminal:")
        print(tunnel_command(
            cfg,
            by_name[cfg.control.name].get_management_ip(),
            by_name["edge-1"].get_management_ip(),
        ))
        print()
        wait_for_api()

    if should("deps"):
        install_deps()
    if should("app"):
        deploy_app(edge_addr, node_cidr, resolve_image_tag(cfg))

    stage("done")
    if should("app"):
        # Only claimed when the app stage actually ran *and* verify_rollout
        # passed, since that is the only point at which it is true. This line
        # previously printed even when every pod was ImagePullBackOff.
        info("Grafana, once the tunnel is open: http://localhost:30080/grafana")
        info(f"Verify:  KUBECONFIG={KUBECONFIG.relative_to(ROOT)} ./fc.sh k8s-verify")
    else:
        info(f"stages run: {', '.join(n for n in STAGE_NAMES if should(n))}")


def tunnel_command(cfg: Config, control_mgmt: str, edge_mgmt: str) -> str:
    """The SSH forwards, addressed by *management* IP.

    Not the FABNetv4 address. The bastion has no route to the dataplane
    network, so `ssh -J bastion ubuntu@10.130.129.2` hangs and eventually
    reports "Connection timed out during banner exchange" -- which reads like a
    bastion or key problem rather than a wrong destination. FABNetv4 is for
    traffic *between* nodes; the bastion reaches a VM only on the management
    address, which on FABRIC is IPv6.

    The forwards still say localhost, because they are resolved on the far side
    of the hop: 127.0.0.1:6443 is the RKE2 API server and 127.0.0.1:30080 is
    the ingress-nginx NodePort, both bound on every node's loopback.

    Written on one line each: the printed command gets pasted into whatever
    shell the operator has, and a trailing backslash is a line continuation in
    bash but not in PowerShell, where it silently truncates the command.
    """
    user = os.environ.get("FABRIC_BASTION_USERNAME", "<bastion-user>")
    key = os.environ.get("FABRIC_SLICE_PRIVATE_KEY_FILE", "<sliver-key>")
    bastion = os.environ.get("FABRIC_BASTION_HOST", "bastion.fabric-testbed.net")
    return textwrap.indent(
        textwrap.dedent(
            f"""\
            # kubectl (6443) and Grafana/ingress (30080), via cp-1:
            ssh -i {key} -J {user}@{bastion} -L 6443:localhost:6443 -L 30080:localhost:30080 ubuntu@{control_mgmt}

            # 30443 (ingest) lives on edge-1, so for device traffic from your
            # laptop use a second session:
            ssh -i {key} -J {user}@{bastion} -L 30443:localhost:30443 ubuntu@{edge_mgmt}"""
        ),
        "      ",
    )


def cmd_tunnel(cfg: Config, _args) -> None:
    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    if slice_ is None:
        die(f"no slice named '{cfg.slice_name}'")
    addresses, _ = configure_network(slice_, cfg)
    stage("tunnels")
    by_name = {n.get_name(): n for n in slice_.get_nodes()}
    print(tunnel_command(
        cfg,
        by_name[cfg.control.name].get_management_ip(),
        by_name["edge-1"].get_management_ip(),
    ))


def harden_key_file(key: Path) -> None:
    """Make a key fablib just wrote actually usable by OpenSSH on Windows.

    Two separate problems, both silent:

    1. fablib writes keys in Python *text* mode, so on Windows every "\\n"
       becomes "\\r\\n". OpenSSH cannot parse the mangled base64 and fails with
       `Load key "...": error in libcrypto` -- but only at the moment it tries
       to *sign*. The public half parses fine, so `ssh -v` reports
       "Server accepts key" and then "Permission denied", which reads exactly
       like a key that was never registered. It is the most misleading failure
       in this whole flow, so it is fixed rather than documented.

    2. Windows' OpenSSH reads the ACL, not the mode bits, and refuses a private
       key other accounts can read. chmod does nothing here, so the ACL half is
       restrict_to_current_user() -- shared with the fetched kubeconfig, which
       is a credential of the same weight and was not getting it.
    """
    if not key.is_file():
        return

    raw = key.read_bytes()
    unixed = raw.replace(b"\r\n", b"\n")
    if unixed != raw:
        key.write_bytes(unixed)
        ok(f"{key.name}: converted CRLF to LF ({len(raw)} -> {len(unixed)} bytes)")

    if key.suffix == ".pub":
        return  # a public key is meant to be readable
    restrict_to_current_user(key)


def cmd_reset(cfg: Config, args) -> None:
    """Tear RKE2 down on every node, leaving the slice itself untouched.

    Needed when something fixed at cluster-creation time has to change. The
    cluster and service CIDRs are the case that forced this to exist: RKE2
    derives them from the node's primary address on first start, and on FABRIC
    that is the IPv6 management address, so the cluster comes up IPv6-only and
    canal cannot reach the kubernetes Service to install the CNI. Restarting
    with a corrected config does nothing, because the CIDRs are already in
    etcd -- the datastore has to go.

    This destroys the Kubernetes cluster and everything in it, **including the
    database**. It does not delete the slice, so the VMs, their addresses and
    the lease survive and the next `up --only rke2` rebuilds in minutes rather
    than re-provisioning.

    The database has to go with it, and that is not merely tidiness.
    ensure_db_secret() mints a fresh secrets.token_urlsafe(24) whenever the
    fleet-db Secret is absent, while the timescale/timescaledb entrypoint
    honours POSTGRES_PASSWORD only at initdb. Leaving PGDATA behind on
    local-path's data root therefore produced the worst of both outcomes: the
    old database survived, the password that opens it did not, and all twelve
    secretKeyRef consumers failed with `password authentication failed for user
    "fleet"` -- which reads as a Secret-plumbing bug rather than a stale volume.
    """
    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    if slice_ is None:
        die(f"no slice named '{cfg.slice_name}'")

    if not args.yes:
        print(f"\n{_BOLD}About to destroy the Kubernetes cluster on all "
              f"{len(cfg.nodes)} nodes.{_OFF}")
        print("The slice, its VMs and the lease survive. Everything running on")
        print(f"{_BOLD}the cluster does not, and that includes the database:{_OFF} etcd,")
        print("every workload, and every local-path volume -- the readings table,")
        print("JetStream's store and the pg-backup target. Anything not already")
        print("dumped elsewhere is gone for good.")
        print("Type the slice name to confirm: ", end="")
        if input().strip() != cfg.slice_name:
            die("not confirmed; nothing changed")

    # local-path-provisioner's data root, which is where every PVC in the
    # overlay actually lives. It is not under /var/lib/rancher, so the previous
    # four paths missed it entirely.
    LOCAL_PATH_ROOT = "/opt/local-path-provisioner"

    by_name = {n.get_name(): n for n in slice_.get_nodes()}
    residue: list[str] = []
    skipped: list[str] = []
    for node_cfg in cfg.nodes:
        node = by_name.get(node_cfg.name)
        if node is None:
            skipped.append(node_cfg.name)
            continue
        stage(f"resetting {node_cfg.name}")
        # killall first: it stops the services and unwinds the network
        # namespaces and mounts that a plain `rm -rf` would leave behind.
        remote(node, "sudo /usr/local/bin/rke2-killall.sh >/dev/null 2>&1 || true",
               "rke2-killall", check=False)
        remote(node, "sudo systemctl disable --now rke2-server rke2-agent "
                     ">/dev/null 2>&1 || true", check=False)
        remote(node, "sudo rm -rf /var/lib/rancher/rke2 /etc/rancher/rke2 "
                     "/etc/rancher/node /var/lib/kubelet", check=False)
        # Every node, not just the state tier. local-path binds a volume to
        # whichever node the pod landed on, and `up` is free to reschedule --
        # so assuming the data is only on state-1 is how a stale PGDATA
        # survives a reset that reported success.
        remote(node, f"sudo rm -rf {LOCAL_PATH_ROOT}",
               f"removing {LOCAL_PATH_ROOT}", check=False)
        left = remote(node, f"ls -1 /var/lib/rancher/rke2 {LOCAL_PATH_ROOT} "
                            "2>/dev/null | wc -l", check=False)
        if left.strip() in ("0", ""):
            ok(f"{node_cfg.name}: cleared")
        else:
            # A warn, not an ok. Leftovers here are the one plausible route
            # back to C-007's symptom, and reporting them through ok() while
            # the summary claimed success is how that would go unnoticed.
            residue.append(f"  {node_cfg.name}: {left.strip()} entr(y/ies) remain")
            warn(f"{node_cfg.name}: {left.strip()} entries remain under "
                 f"/var/lib/rancher/rke2 or {LOCAL_PATH_ROOT}")

    stage("done")
    if residue or skipped:
        # Do not claim the database is gone when something was left behind or a
        # node was never reached. A surviving PGDATA is worse than a failed
        # reset: timescale/timescaledb honours POSTGRES_PASSWORD only at
        # initdb, so the next `up` mints a fresh fleet-db Secret that the old
        # database ignores, and all twelve secretKeyRef consumers fail with
        # `password authentication failed for user "fleet"` -- which reads as a
        # Secret-plumbing bug, not a stale volume.
        warn("the reset did not fully complete, so the database may have"
             " survived")
        if residue:
            info("Left behind:")
            for line in residue:
                info(line)
        if skipped:
            info(f"Not reached (absent from the slice): {', '.join(skipped)}")
        info("")
        info("Check and clear it by hand before the next `up`, or that `up`"
             " will")
        info("mint a password the surviving Postgres ignores:")
        info("")
        info(f"    sudo rm -rf {LOCAL_PATH_ROOT}")
        info("")
        info("Then rebuild with:  fleetctl.py up --only rke2,kubeconfig")
    else:
        ok("every node cleared, including the database volumes")
        info("The next `up` mints a fresh fleet-db Secret and Postgres runs")
        info("initdb against it, so the two agree.")
        info("rebuild with:  fleetctl.py up --only rke2,kubeconfig")


def cmd_keys(cfg: Config, _args) -> None:
    """Mint and register a bastion key, via fablib's own flow.

    You cannot register a bastion key you generated yourself: the Core API's
    create_ssh_keys call takes a key *type*, not a public key, so FABRIC always
    mints the pair and hands back the private half. The portal works the same
    way. Sliver keys are different -- fablib injects whatever
    FABRIC_SLICE_PUBLIC_KEY_FILE contains into each VM at slice creation, so a
    self-generated sliver key needs no registration at all.

    verify_and_configure leaves a valid bastion key alone, so this is safe to
    re-run; it is also what to run when the key expires.
    """
    check_local(require_kubectl=False)
    fablib = connect(cfg)

    stage("validating FABRIC configuration and bastion keys")
    info("a bastion key that is missing or expired is regenerated and")
    info(f"written to {os.environ['FABRIC_BASTION_KEY_LOCATION']}")
    fablib.verify_and_configure()

    # Written by Python, so it carries inherited ACLs. Windows' OpenSSH reads
    # the ACL rather than the mode bits, and refuses a key other accounts can
    # read -- chmod alone does not fix it.
    for var in (
        "FABRIC_BASTION_KEY_LOCATION",
        "FABRIC_SLICE_PRIVATE_KEY_FILE",
        "FABRIC_SLICE_PUBLIC_KEY_FILE",
    ):
        path = os.environ.get(var)
        if path:
            harden_key_file(Path(path))

    stage("confirm it works before creating a slice")
    info("`check` never opens an SSH connection, so it passes either way:")
    info("")
    info("    ssh -o BatchMode=yes -v bastion.fabric-testbed.net exit")
    info("")
    info("Look for 'Authentication succeeded (publickey)'. The session then")
    info("closes immediately -- the bastion grants no shell, which is normal.")


def cmd_status(cfg: Config, _args) -> None:
    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    if slice_ is None:
        info(f"no slice named '{cfg.slice_name}'")
        return

    stage(f"slice '{cfg.slice_name}'  state={slice_.get_state()}")
    try:
        info(f"lease ends {slice_.get_lease_end()}")
    except Exception:  # noqa: BLE001
        pass
    print(slice_.list_nodes())

    if KUBECONFIG.is_file():
        stage("cluster (needs the tunnel open)")
        result = kubectl(["get", "nodes", "-L", "tier"], check=False, quiet=True)
        if result.returncode == 0:
            print(result.stdout)
            kubectl(["-n", "fleet", "get", "pods", "-o", "wide"], check=False)
        else:
            info("API not reachable -- is the tunnel up?")


def cmd_kubeconfig(cfg: Config, _args) -> None:
    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    if slice_ is None:
        die(f"no slice named '{cfg.slice_name}'")
    addresses, _ = configure_network(slice_, cfg)
    by_name = {n.get_name(): n for n in slice_.get_nodes()}
    fetch_kubeconfig(by_name[cfg.control.name], addresses[cfg.control.name])


LEASE_FORMATS = (
    "%Y-%m-%d %H:%M:%S %z",
    "%Y-%m-%d %H:%M:%S +0000",
    "%Y-%m-%d %H:%M:%S",
)


def parse_lease_end(raw) -> datetime | None:
    """fablib's lease end as an aware datetime, or None if it cannot be read."""
    if not raw:
        return None
    if isinstance(raw, datetime):
        return raw if raw.tzinfo else raw.replace(tzinfo=timezone.utc)
    text = str(raw).strip()
    for fmt in LEASE_FORMATS:
        try:
            parsed = datetime.strptime(text, fmt)
        except ValueError:
            continue
        return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)
    try:  # last resort: fablib has returned ISO-8601 in some versions
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def cmd_renew(cfg: Config, args) -> None:
    """Extend the slice lease by whole days, measured from now.

    `days=` is passed to fablib rather than a formatted end date, and that is
    the entire fix for three separate defects in the string round-trip:

      * `Slice.renew(end_date)` does `days = (end - datetime.now(utc)).days`,
        and because milliseconds elapse between this process computing `now`
        and fablib computing its own, the delta is `days - epsilon` and `.days`
        floors it -- so `renew --days 14` renewed for **13**.
      * At `--days 1` that floors to 0, `lease_in_hours=0` is falsy, fablib
        skips the lease branch entirely and `_is_modify()` falls through to
        `modify(slice_id, slice_graph)` -- **re-submitting the topology instead
        of extending the lease.**
      * `or end.isoformat()` was unreachable; `strftime` never returns "".

    Passing `days=` goes straight to `submit(lease_in_hours=days * 24)` with no
    parsing in between, so the number asked for is the number requested.
    """
    if args.days < 1:
        die(f"--days must be at least 1, got {args.days}",
            "A lease is renewed in whole days. Below 1 fablib re-submits the"
            " slice\ntopology instead of extending the lease.")

    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    if slice_ is None:
        die(f"no slice named '{cfg.slice_name}'")

    # The new end is computed from *now*, not from the current end, so renewing
    # a slice with 20 days left to --days 14 shortens it. Refuse to do that
    # silently: losing a slice mid-experiment to a command whose job is to keep
    # it alive is the worst possible direction for this to fail.
    requested_end = datetime.now(timezone.utc) + timedelta(days=args.days)
    current_end = parse_lease_end(_safe_lease_end(slice_))
    if current_end is None:
        warn("could not read the current lease end, so this renewal cannot be")
        warn("checked against it -- it sets the end, it does not add to it")
    elif requested_end < current_end and not getattr(args, "force", False):
        remaining = current_end - datetime.now(timezone.utc)
        die(
            f"--days {args.days} would SHORTEN this lease",
            f"current end    {current_end:%Y-%m-%d %H:%M} UTC "
            f"({remaining.days}d {remaining.seconds // 3600}h left)\n"
            f"requested end  {requested_end:%Y-%m-%d %H:%M} UTC\n\n"
            "`renew` sets the end relative to now rather than extending what is\n"
            "there, so a smaller --days than the time remaining moves the end\n"
            "backwards. Ask for more days, or pass --force if shortening is\n"
            "what you meant.",
        )

    stage(f"renewing until {requested_end:%Y-%m-%d %H:%M} UTC "
          f"({args.days} days)")
    slice_.renew(days=args.days)
    ok(f"renewed for {args.days} day(s)")


def _safe_lease_end(slice_):
    try:
        return slice_.get_lease_end()
    except Exception as exc:  # noqa: BLE001 - fablib raises bare Exceptions
        warn(f"could not read the lease end: {exc}")
        return None


def cmd_destroy(cfg: Config, args) -> None:
    check_local(require_kubectl=False)
    fablib = connect(cfg)
    slice_ = find_slice(fablib, cfg.slice_name)
    deleted = False
    if slice_ is None:
        info(f"no slice named '{cfg.slice_name}' -- nothing to delete")
    else:
        # Deleting a slice destroys the VMs and their local-path volumes, and
        # the data tier is single-node by design (§10). Anything not in a
        # pg-backup dump is gone.
        if not args.yes:
            print(f"\n{_BOLD}About to delete slice '{cfg.slice_name}' "
                  f"({slice_.get_state()}).{_OFF}")
            print("All five VMs and every local-path volume go with it -- the")
            print("database included. Type the slice name to confirm: ", end="")
            if input().strip() != cfg.slice_name:
                die("not confirmed; nothing deleted")

        slice_.delete()
        deleted = True
        ok("slice deleted")

    # Outside both branches, which was the finding: fablib's get_slice(name=)
    # queries with excludes=[Dead, Closing], so an expired slice is invisible to
    # find_slice and took the "nothing to delete" path every time -- leaving a
    # cluster-admin kubeconfig on disk pointing at a cluster that no longer
    # exists, which `status` would then try to use.
    #
    # But scoped to this slice. KUBECONFIG is one fixed path, not one per slice,
    # so an unconditional unlink means `destroy --slice-name <typo>` deletes the
    # working credential for the cluster the operator is actually using, on a
    # command that found nothing and deleted nothing. Removing it is only
    # defensible when the file plausibly belongs to the target: either this
    # command just deleted that slice, or the target is the default name the
    # kubeconfig would have been fetched under.
    owns_kubeconfig = deleted or cfg.slice_name == Config.slice_name
    if KUBECONFIG.is_file() and owns_kubeconfig:
        KUBECONFIG.unlink()
        info(f"removed {KUBECONFIG.relative_to(ROOT)}")
    elif KUBECONFIG.is_file():
        info(f"left {KUBECONFIG.relative_to(ROOT)} alone -- nothing was deleted")
        info(f"and it was not fetched for '{cfg.slice_name}'")


# --------------------------------------------------------------------------- #


COMMANDS = {
    "check": cmd_check,
    "up": cmd_up,
    "keys": cmd_keys,
    "status": cmd_status,
    "kubeconfig": cmd_kubeconfig,
    "tunnel": cmd_tunnel,
    "renew": cmd_renew,
    "reset": cmd_reset,
    "destroy": cmd_destroy,
}


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="fleetctl.py",
        description="Provision FleetController on FABRIC.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        # Derived from STAGES rather than restated, so the names argparse
        # accepts and the names --help advertises cannot drift apart.
        epilog="Run `check` first. It is read-only and creates nothing.\n\n"
        "Stages of `up`, usable with --only:\n"
        + "".join(f"  {name:11s} {why}\n" for name, why in STAGES)
        + "\ne.g.  fleetctl.py up --only deps,app      (tunnel already open)\n",
    )
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument("--slice-name", default=None, help="default: fleetcontroller")
    parser.add_argument("--site", default=None, help="FABRIC site, e.g. STAR")
    parser.add_argument("--image", default=None, help="default: default_ubuntu_22")
    parser.add_argument("--rke2-version", default=None, help="default: stable channel")
    parser.add_argument("--only", default=None,
                        help=f"comma-separated stages of `up`: "
                             f"{','.join(STAGE_NAMES)}")
    parser.add_argument(
        "--image-tag", default=None,
        help="tag for the five GHCR images (default: sha-$(git rev-parse HEAD),"
             " which is what CI publishes)",
    )
    parser.add_argument(
        "--lease-days", type=int, default=None,
        help=f"slice lease length for `up` (default: {Config.lease_days})",
    )
    # `renew --days` and the lease `up` requests are the same quantity, so
    # --days defaults to whatever cfg.lease_days ends up being rather than
    # carrying its own independent copy of 14.
    parser.add_argument("--days", type=int, default=None,
                        help="renew: lease length (default: --lease-days)")
    parser.add_argument("--yes", action="store_true",
                        help="destroy/reset: skip confirmation")
    parser.add_argument(
        "--force", action="store_true",
        help="renew: allow a --days that shortens the current lease",
    )
    parser.add_argument(
        "--destroy-on-error", action="store_true",
        help="up: delete the slice if a stage fails, but only when this run"
             " created it (default: leave it and print how to delete it)",
    )
    args = parser.parse_args()

    cfg = Config()
    if args.slice_name:
        cfg.slice_name = args.slice_name
    if args.site:
        cfg.site = args.site
    if args.image:
        cfg.image = args.image
    if args.rke2_version:
        cfg.rke2_version = args.rke2_version
    if args.image_tag:
        cfg.image_tag = args.image_tag
    if args.lease_days is not None:
        if args.lease_days < 1:
            die(f"--lease-days must be at least 1, got {args.lease_days}")
        cfg.lease_days = args.lease_days
    if args.days is None:
        args.days = cfg.lease_days

    try:
        COMMANDS[args.command](cfg, args)
    except KeyboardInterrupt:
        # cmd_up catches this itself and prints the slice's state, its lease end
        # and the destroy command, then re-raises -- so by the time it arrives
        # here the operator has already been told what is still running. Every
        # other subcommand either creates nothing or is already past the point
        # of no return.
        die("interrupted", "If a slice was being built, the block above says"
                           " where it stands.")


if __name__ == "__main__":
    main()
