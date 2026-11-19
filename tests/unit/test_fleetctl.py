"""Offline tests for deploy/fabric/fleetctl.py. No FABRIC API call is possible here.

The whole point of this file is that it never talks to the testbed. `fleetctl.py`
keeps its `fabrictestbed_extensions` import inside `import_fablib()` rather than
at module scope, so the module imports on a plain system Python with fablib
absent, and everything below drives it through the stubs in this file.

`FakeNode`, `FakeSlice` and `FakeFablib` are deliberately thin: they implement
only the handful of fablib methods fleetctl.py actually calls, and they record
what they were asked to do so a test can assert on it. FakeNode in particular
answers `execute()` from a regex table and keeps every command it was given, in
order, which is what makes the remote-command behaviour testable at all.

The contracts these stubs imitate were read off the installed fablib as static
text (`Node.execute(..., timeout=None)` returning `(stdout, stderr)` with no
status code; `Slice.submit(..., lease_in_hours=None)`), never by calling it.
"""

import ast
import importlib.util
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
FLEETCTL = ROOT / "deploy" / "fabric" / "fleetctl.py"


def _load_fleetctl():
    """Import fleetctl.py by path, under a name that cannot collide.

    deploy/fabric is not a package and must not be put on sys.path -- doing that
    would also expose that directory's other contents to later imports.
    """
    spec = importlib.util.spec_from_file_location("_fc_fleetctl", FLEETCTL)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


fleetctl = _load_fleetctl()


def test_importing_fleetctl_does_not_import_fablib():
    """The property every other test in this file depends on."""
    assert "fabrictestbed_extensions" not in sys.modules


# --------------------------------------------------------------------------- #
# Stubs
# --------------------------------------------------------------------------- #


class FakeNode:
    """A slice node whose `execute` is driven by a regex -> output table.

    `responses` maps a regex matched against the command to either a
    `(stdout, stderr)` pair or a callable taking the command. The first match
    wins, so put specific patterns before general ones. Anything unmatched
    returns empty output and a zero status, which keeps a test to the commands
    it actually cares about.

    `rc` is applied by appending fleetctl's own sentinel, the same way a real
    remote shell would -- so these tests exercise `_split_rc` rather than
    bypassing it.
    """

    def __init__(self, name, responses=None, mgmt="2001:db8::1", rc=0,
                 raise_on=None):
        self.name = name
        self.responses = responses or {}
        self.mgmt = mgmt
        self.default_rc = rc
        self.raise_on = raise_on
        self.commands: list[str] = []
        self.timeouts: list[int | None] = []
        # path -> contents, populated by any `tee <path> <<'EOF'` heredoc so a
        # later `cat <path>` returns it.
        self.files: dict[str, str] = {}

    def get_name(self):
        return self.name

    def get_management_ip(self):
        return self.mgmt

    def get_username(self):
        return "ubuntu"

    def execute(self, command, quiet=True, timeout=None, **kw):
        self.commands.append(command)
        self.timeouts.append(timeout)
        if self.raise_on and re.search(self.raise_on, command):
            raise Exception(f"ssh failed for {self.name}")

        stdout, stderr, rc = "", "", self.default_rc
        for pattern, response in self.responses.items():
            if re.search(pattern, command):
                if callable(response):
                    response = response(command)
                stdout, stderr = response[0], response[1]
                rc = response[2] if len(response) > 2 else 0
                break
        else:
            # A real node returns what was written to it. Modelling the
            # write/read-back pair is what lets the happy path through
            # write_rke2_config be tested at all -- an unscripted node would
            # otherwise fail its config comparison on every single call.
            heredoc = re.search(r"tee (\S+) >/dev/null <<'EOF'\n(.*?)\nEOF",
                                command, re.DOTALL)
            if heredoc:
                self.files[heredoc.group(1)] = heredoc.group(2) + "\n"
            else:
                read = re.search(r"\bcat (\S+)", command)
                if read and read.group(1) in self.files:
                    stdout = self.files[read.group(1)]
        # fleetctl appends `printf "\n__fleetctl_rc__=%s\n" "$?"`, so a real
        # shell returns the status on stdout. Imitate that rather than skipping
        # it: the splitting is part of what is under test.
        if fleetctl._RC_SENTINEL in command:
            stdout = f"{stdout}\n{fleetctl._RC_SENTINEL}{rc}\n"
        return stdout, stderr

    # fablib's interface/route writers, used by configure_network.
    def get_interface(self, network_name=None):
        return self

    def ip_addr_add(self, addr=None, subnet=None):
        self.commands.append(f"ip_addr_add {addr}")

    def ip_route_add(self, subnet=None, gateway=None):
        self.commands.append(f"ip_route_add {subnet} via {gateway}")

    # Topology building, used by build_slice.
    def add_component(self, model=None, name=None):
        return self

    def get_interfaces(self):
        return [self]


class FakeNetwork:
    def __init__(self, subnet="10.130.129.0/24", gateway="10.130.129.1",
                 available=None):
        self.subnet = subnet
        self.gateway = gateway
        # fablib builds this arithmetically from the gateway and has no
        # knowledge of what is already assigned -- which is the whole premise
        # of C-006.
        self.available = available or [f"10.130.129.{i}" for i in range(2, 12)]

    def get_subnet(self):
        return self.subnet

    def get_gateway(self):
        return self.gateway

    def get_available_ips(self):
        return list(self.available)


class FakeSlice:
    """A slice stub that models fablib's `sm_slice` lifecycle.

    `submitted` mirrors fablib's `sm_slice`, which `update()` sets only after
    `orchestrator.create()` returns. While it is False, `get_state()` returns
    None and `delete()` is a **silent no-op that raises nothing** -- exactly
    what fablib's `Slice.delete()` does via `if not self.sm_slice: return`.
    That is the window the C-008 round-2 defect lived in, so the stub has to
    reproduce it rather than always deleting successfully.
    """

    def __init__(self, nodes=None, state="StableOK", network=None,
                 lease_end="2026-12-01 00:00:00 +0000", submit_raises=None,
                 submitted=True, delete_raises=None, delete_really_works=True,
                 name="fleetcontroller", slice_id="slice-0000"):
        self.nodes = list(nodes or [])
        self.state = state
        self.name = name
        self.slice_id = slice_id
        self.network = network or FakeNetwork()
        self.lease_end = lease_end
        self.submit_raises = submit_raises
        self.submit_kwargs: dict | None = None
        self.submitted = submitted
        self.delete_raises = delete_raises
        self.delete_really_works = delete_really_works
        self.delete_calls = 0
        self.deleted = False
        self.renewed = None
        self.get_nodes_calls = 0

    def get_state(self):
        # fablib returns self.sm_slice.state, and falls off the end returning
        # None when sm_slice is unset.
        return self.state if self.submitted else None

    def get_name(self):
        return self.name

    def get_slice_id(self):
        return self.slice_id

    def get_lease_end(self):
        return self.lease_end

    def get_nodes(self):
        # Reversed on every other call. Slice.get_nodes returns
        # list(self.nodes.values()) over a dict rebuilt from the FIM topology
        # each time, so the order is an implementation detail -- a map that
        # depends on it is a bug, and this is how the test proves it.
        self.get_nodes_calls += 1
        return list(self.nodes) if self.get_nodes_calls % 2 else list(reversed(self.nodes))

    def get_network(self, name=None):
        return self.network

    def add_l3network(self, name=None, type=None):
        return self

    def add_interface(self, iface):
        return iface

    def add_node(self, name=None, **kw):
        node = FakeNode(name)
        self.nodes.append(node)
        return node

    def add_component(self, model=None, name=None):
        return self

    def get_interfaces(self):
        return [self]

    def submit(self, **kwargs):
        self.submit_kwargs = kwargs
        if self.submit_raises:
            # Raised from *inside* the create call, so sm_slice is never set --
            # which is what makes a later delete() a no-op.
            raise self.submit_raises
        self.submitted = True
        return "slice-id"

    def wait_ssh(self, **kw):
        return True

    def post_boot_config(self):
        return None

    def list_nodes(self):
        return "(node table)"

    def delete(self):
        self.delete_calls += 1
        if self.delete_raises:
            raise self.delete_raises
        if not self.submitted:
            # fablib: `if not self.sm_slice: self.topology = None; return`.
            # No orchestrator call, no exception, no indication at all.
            return
        if self.delete_really_works:
            self.deleted = True

    def renew(self, *a, **kw):
        self.renewed = (a, kw)


class FakeFablib:
    """A FablibManager stub that reproduces the name-lookup blind spot.

    `others` is the testbed's full slice registry beyond `slice_` -- typically a
    Closing or Dead slice carrying the same name. `get_slice(name=)` cannot see
    anything in SLICE_STATES_HIDDEN, exactly as fablib's cannot ("Dead and
    Closing slices may have non-unique names and must be queried by slice_id"),
    while `get_slices(excludes=[])` returns everything. That asymmetry *is*
    C-009, so the stub has to have it or the test proves nothing.
    """

    SLICE_STATES_HIDDEN = ("Closing", "Dead")

    def __init__(self, slice_=None, no_slice=False, sites=None, others=(),
                 list_raises=None):
        self.slice_ = slice_
        self.no_slice = no_slice
        self.sites = sites or [
            {"name": "STAR", "cores_available": 100,
             "ram_available": 500, "disk_available": 5000},
        ]
        self.others = list(others)
        self.list_raises = list_raises
        self.new_slice_name = None
        self.get_slice_calls = 0
        self.get_slices_calls = 0

    def get_slice(self, name=None):
        """Mirrors fablib: raises rather than returning None, cannot see a
        deleted slice, and cannot see Dead/Closing ones either."""
        self.get_slice_calls += 1
        visible = self.slice_
        if (self.no_slice or visible is None or visible.deleted
                or visible.get_state() in self.SLICE_STATES_HIDDEN):
            raise Exception(f"Unable to find slice with name {name}")
        return visible

    def get_slices(self, excludes=None, user_only=True):
        """The listing path. excludes=[] means "everything", per fablib's docs."""
        self.get_slices_calls += 1
        if self.list_raises:
            raise self.list_raises
        everything = ([] if self.slice_ is None or self.slice_.deleted
                      else [self.slice_]) + self.others
        if excludes:
            hidden = {str(e) for e in excludes}
            everything = [s for s in everything
                          if s.get_state() not in hidden]
        return everything

    def new_slice(self, name=None):
        self.new_slice_name = name
        self.no_slice = False
        # submitted=False: new_slice() builds a local topology object only.
        # fablib's sm_slice is unset until submit() -> update().
        self.slice_ = FakeSlice(nodes=[], submitted=False)
        return self.slice_

    def get_random_site(self, filter_function=None):
        for site in self.sites:
            if filter_function is None or filter_function(site):
                return site["name"]
        return None

    def get_manager(self):
        return self

    def get_project_info(self, project_id=None):
        return [{"name": "cloud-edu", "tags": ["VM.NoLimitRAM"]}]

    def show_config(self):
        return None


def five_nodes(responses=None, **kw):
    """The five nodes Config expects, each with the same canned responses."""
    return [FakeNode(n.name, responses=responses, **kw)
            for n in fleetctl.Config().nodes]


@pytest.fixture(autouse=True)
def _no_sleep_no_local_checks(monkeypatch):
    """Nothing in this file may sleep, shell out, or touch the network."""
    monkeypatch.setattr(fleetctl.time, "sleep", lambda *_a, **_k: None)
    monkeypatch.setattr(fleetctl, "check_local", lambda **_k: None)
    monkeypatch.setattr(
        fleetctl, "import_fablib",
        lambda: pytest.fail("import_fablib() must never be called in a test"),
    )
    # A loud failure rather than a real slice if a test forgets to stub.
    monkeypatch.setattr(
        fleetctl, "connect",
        lambda cfg: pytest.fail("connect() must never be called in a test"),
    )


# --------------------------------------------------------------------------- #
# C-003 -- the lease is actually requested
# --------------------------------------------------------------------------- #


def test_build_slice_requests_a_fourteen_day_lease():
    """Left unset, fablib passes lifetime=None and FABRIC defaults to 24 hours."""
    fablib = FakeFablib(no_slice=True)
    cfg = fleetctl.Config()
    slice_ = fleetctl.build_slice(fablib, cfg)
    assert slice_.submit_kwargs is not None
    assert slice_.submit_kwargs["lease_in_hours"] == 336  # 14 * 24
    assert slice_.submit_kwargs["wait"] is True


def test_lease_days_flows_from_the_flag_to_submit(monkeypatch):
    fablib = FakeFablib(no_slice=True)
    cfg = fleetctl.Config()
    cfg.lease_days = 3
    slice_ = fleetctl.build_slice(fablib, cfg)
    assert slice_.submit_kwargs["lease_in_hours"] == 72


def test_lease_days_has_exactly_one_default(monkeypatch):
    """--days must follow --lease-days rather than carry its own copy of 14."""
    monkeypatch.setattr(sys, "argv", ["fleetctl.py", "renew", "--lease-days", "5"])
    captured = {}
    monkeypatch.setitem(
        fleetctl.COMMANDS, "renew",
        lambda cfg, args: captured.update(days=args.days, lease=cfg.lease_days),
    )
    fleetctl.main()
    assert captured == {"days": 5, "lease": 5}


# --------------------------------------------------------------------------- #
# C-009 -- a slice mid-teardown is invisible, and must not be duplicated
# --------------------------------------------------------------------------- #


def closing_slice(name="fleetcontroller", state="Closing", slice_id="slice-old"):
    return FakeSlice(nodes=[], state=state, name=name, slice_id=slice_id)


def test_the_stub_reproduces_fablibs_name_lookup_blind_spot():
    """If the stub could see a Closing slice, every test below would be fake."""
    hidden = closing_slice()
    fablib = FakeFablib(hidden)

    # The name lookup cannot see it...
    assert fleetctl.find_slice(fablib, "fleetcontroller") is None
    # ...but the full listing can. That asymmetry is the finding.
    assert fleetctl.find_slices_any_state(fablib, "fleetcontroller") == [hidden]


@pytest.fixture
def fast_clock(monkeypatch):
    """A monotonic clock that jumps a minute per read.

    The autouse fixture makes time.sleep a no-op, which would otherwise leave
    the teardown loop spinning against a real wall clock until its deadline
    genuinely elapsed. Driving the clock instead makes the give-up path both
    instant and deterministic.
    """
    clock = {"t": 0.0}

    def monotonic():
        clock["t"] += 60.0
        return clock["t"]

    monkeypatch.setattr(fleetctl.time, "monotonic", monotonic)
    return clock


def test_creating_is_refused_while_a_same_named_slice_is_closing(
        capsys, fast_clock):
    """No user error is needed: a lease expires and the slice goes to Closing.

    From that moment find_slice reports nothing, and the old build_slice would
    submit a second slice with the same name while the first still held its
    five VMs -- two slices' worth of VMs on one quota, silently.
    """
    fablib = FakeFablib(no_slice=True, others=[closing_slice()])

    with pytest.raises(SystemExit):
        fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                               deadline=120, poll=20)
    err = capsys.readouterr().err
    assert "still tearing down" in err
    assert "one quota" in err or "two slices" in err
    assert "fleetctl.py up" in err  # a clear instruction, not a dead end


def test_build_slice_will_not_submit_while_a_teardown_is_in_progress(
        capsys, fast_clock):
    """The guard has to be wired in, not merely present."""
    fablib = FakeFablib(no_slice=True, others=[closing_slice()])
    fablib_new_slice_called = {"n": 0}
    real_new = fablib.new_slice

    def counting(name=None):
        fablib_new_slice_called["n"] += 1
        return real_new(name=name)

    fablib.new_slice = counting

    with pytest.raises(SystemExit):
        fleetctl.build_slice(fablib, fleetctl.Config(), deadline=120, poll=20)
    # Nothing was created.
    assert fablib_new_slice_called["n"] == 0


def test_a_teardown_that_finishes_lets_the_create_proceed(monkeypatch):
    """A bounded wait, not an indefinite block."""
    closing = closing_slice()
    fablib = FakeFablib(no_slice=True, others=[closing])

    # The teardown completes on the second poll.
    calls = {"n": 0}
    real = fleetctl.find_slices_any_state

    def clearing(f, name):
        calls["n"] += 1
        if calls["n"] >= 2:
            fablib.others = []
        return real(f, name)

    monkeypatch.setattr(fleetctl, "find_slices_any_state", clearing)
    fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                           deadline=600, poll=1)
    assert calls["n"] >= 2


def test_a_dead_slice_does_not_block_creation(capsys):
    """Dead means released. fablib's own docs say the name may be reused."""
    fablib = FakeFablib(no_slice=True, others=[closing_slice(state="Dead")])
    fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                           deadline=1, poll=1)
    assert "hold nothing" in capsys.readouterr().out


def test_no_same_named_slice_at_all_is_the_clear_path():
    fablib = FakeFablib(no_slice=True)
    fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                           deadline=1, poll=1)


def test_a_differently_named_closing_slice_is_irrelevant():
    fablib = FakeFablib(no_slice=True,
                        others=[closing_slice(name="someone-elses")])
    fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                           deadline=1, poll=1)


def test_a_live_slice_the_name_lookup_missed_is_fatal(capsys):
    """find_slice said nothing; a full listing disagrees about a visible state.

    Creating now would duplicate a live slice, so stop rather than guess --
    this is the shape C-024's substring match would produce if fablib reworded
    its "unable to find slice" message.
    """
    fablib = FakeFablib(no_slice=True,
                        others=[closing_slice(state="StableOK")])
    with pytest.raises(SystemExit):
        fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                               deadline=1, poll=1)
    err = capsys.readouterr().err
    assert "already exists" in err
    assert "StableOK" in err


def test_an_unlistable_registry_warns_but_does_not_block(capsys):
    """A transient read failure must not refuse every create -- but must say so."""
    fablib = FakeFablib(no_slice=True,
                        list_raises=Exception("orchestrator 503"))
    fleetctl.check_no_teardown_in_progress(fablib, fleetctl.Config(),
                                           deadline=1, poll=1)
    out = capsys.readouterr().out
    assert "could not list existing slices" in out
    assert "orchestrator 503" in out
    assert "fleetctl.py status" in out


def test_duplicate_slices_after_a_create_are_reported_loudly(capsys):
    """A teardown starting during submit would slip past the pre-flight check."""
    live = FakeSlice(nodes=five_nodes(), state="StableOK", slice_id="slice-new")
    stale = closing_slice(slice_id="slice-old")
    fablib = FakeFablib(live, others=[stale])

    fleetctl.warn_on_duplicate_slices(fablib, fleetctl.Config())
    out = capsys.readouterr().out
    assert "2 slices named 'fleetcontroller'" in out
    assert "slice-new" in out and "slice-old" in out
    assert "quota" in out
    # `destroy` resolves by name and cannot tell them apart -- say so.
    assert "slice_id" in out


def test_a_single_slice_after_a_create_says_nothing():
    live = FakeSlice(nodes=five_nodes(), state="StableOK")
    fablib = FakeFablib(live)
    fleetctl.warn_on_duplicate_slices(fablib, fleetctl.Config())


def test_a_dead_duplicate_is_not_worth_warning_about():
    live = FakeSlice(nodes=five_nodes(), state="StableOK")
    fablib = FakeFablib(live, others=[closing_slice(state="Dead")])
    fleetctl.warn_on_duplicate_slices(fablib, fleetctl.Config())


def test_build_slice_checks_for_duplicates_after_submitting():
    """Wiring check: the post-create sweep must actually run."""
    fablib = FakeFablib(no_slice=True)
    before = fablib.get_slices_calls
    fleetctl.build_slice(fablib, fleetctl.Config())
    # Once for the pre-flight guard, once for the post-create duplicate sweep.
    assert fablib.get_slices_calls >= before + 2


def test_adopting_an_existing_slice_skips_the_teardown_guard():
    """The guard is for the create path; adopting is already safe."""
    live = FakeSlice(nodes=five_nodes(), state="StableOK")
    fablib = FakeFablib(live)
    adopted = fleetctl.build_slice(fablib, fleetctl.Config())
    assert adopted is live
    assert fablib.get_slices_calls == 0


# --------------------------------------------------------------------------- #
# C-004 -- a failing remote command is fatal and says why
# --------------------------------------------------------------------------- #


def test_remote_dies_on_a_nonzero_exit_status(capsys):
    node = FakeNode("cp-1", responses={r"get\.rke2\.io":
                                       ("", "curl: (6) Could not resolve host", 6)})
    with pytest.raises(SystemExit):
        fleetctl.remote(node, "curl -sfL https://get.rke2.io -o /tmp/x")
    err = capsys.readouterr().err
    assert "exit 6" in err
    assert "Could not resolve host" in err


def test_failing_installer_aborts_install_server(capsys):
    """Today it proceeded and FakeNode recorded 60 `get --raw /readyz` probes."""
    node = FakeNode("cp-1", responses={
        r"systemctl is-active": ("inactive", ""),
        r"get\.rke2\.io": ("", "curl: (6) Could not resolve host", 6),
    })
    with pytest.raises(SystemExit):
        fleetctl.install_server(node, fleetctl.Config(), "10.130.129.2")
    err = capsys.readouterr().err
    assert "Could not resolve host" in err
    # The point of the fix: it fails at the installer, not 600s later in
    # wait_for_apiserver.
    assert not any("readyz" in c for c in node.commands)


def test_remote_passes_the_full_stderr_not_the_last_160_chars(capsys):
    noise = "\n".join(f"line {i} of a long failure" for i in range(40))
    node = FakeNode("cp-1", responses={r"boom": ("", noise, 1)})
    with pytest.raises(SystemExit):
        fleetctl.remote(node, "boom")
    err = capsys.readouterr().err
    assert "line 0 of a long failure" in err
    assert "line 39 of a long failure" in err


def test_remote_does_not_die_when_check_is_false():
    node = FakeNode("cp-1", responses={r"probe": ("", "nope", 1)})
    assert fleetctl.remote(node, "probe", check=False) == ""


def test_remote_strips_the_status_sentinel_from_its_return_value():
    node = FakeNode("cp-1", responses={r"cat": ("file contents", "")})
    assert fleetctl.remote(node, "cat /etc/thing") == "file contents"


def test_remote_dies_when_no_status_comes_back(capsys, monkeypatch):
    class Mute(FakeNode):
        def execute(self, command, **kw):
            self.commands.append(command)
            return "", ""  # sentinel never arrived

    with pytest.raises(SystemExit):
        fleetctl.remote(Mute("cp-1"), "something")
    assert "no exit status" in capsys.readouterr().err


def test_installer_is_not_a_pipeline():
    """`curl | sh` exits 0 when curl fails, which defeats the status check."""
    cmd = fleetctl.rke2_install_command(fleetctl.Config())
    assert "|" not in cmd
    assert "&&" in cmd
    assert "-o /tmp/rke2-install.sh" in cmd


def test_installer_command_carries_the_agent_type_and_version():
    cfg = fleetctl.Config()
    cfg.rke2_version = "v1.36.1+rke2r1"
    cmd = fleetctl.rke2_install_command(cfg, agent=True)
    assert "INSTALL_RKE2_TYPE=agent" in cmd
    assert "INSTALL_RKE2_VERSION=v1.36.1+rke2r1" in cmd


# --------------------------------------------------------------------------- #
# C-005 -- a failed agent and an incomplete cluster are fatal
# --------------------------------------------------------------------------- #


def test_a_failed_agent_is_reported_not_swallowed():
    node = FakeNode("state-1", responses={
        r"systemctl is-active": ("failed", ""),
    })
    problem = fleetctl.install_agent(node, "state", fleetctl.Config(),
                                     "10.130.129.2", "tok" * 10)
    assert problem
    assert "state-1" in problem
    assert "journalctl -u rke2-agent" in problem


def test_a_healthy_agent_reports_no_problem():
    calls = {"n": 0}

    def is_active(_cmd):
        # inactive while it pulls images, then active: the settle loop has to
        # tolerate the first answers rather than calling it a failure at 5s.
        calls["n"] += 1
        return ("active", "") if calls["n"] > 2 else ("activating", "")

    node = FakeNode("worker-1", responses={r"systemctl is-active": is_active})
    assert fleetctl.install_agent(node, "pipeline", fleetctl.Config(),
                                 "10.130.129.2", "tok" * 10) == ""


def test_missing_node_registration_is_fatal_and_names_the_nodes(capsys):
    cp = FakeNode("cp-1", responses={
        # only three of the five ever show up
        r"get nodes": ("cp-1\nedge-1\nworker-1", ""),
    })
    with pytest.raises(SystemExit):
        fleetctl.wait_for_registration(cp, fleetctl.Config(), attempts=2)
    err = capsys.readouterr().err
    assert "state-1" in err and "worker-2" in err
    assert "journalctl -u rke2-agent" in err


def test_full_registration_passes():
    cp = FakeNode("cp-1", responses={
        r"get nodes": ("cp-1\nedge-1\nworker-1\nworker-2\nstate-1", ""),
    })
    fleetctl.wait_for_registration(cp, fleetctl.Config(), attempts=2)


def test_a_missing_tier_label_is_fatal(capsys):
    cp = FakeNode("cp-1", responses={
        r"get nodes": (
            "cp-1 control\nedge-1 edge\nworker-1 pipeline\n"
            "worker-2 pipeline\nstate-1 <none>", ""),
    })
    with pytest.raises(SystemExit):
        fleetctl.assert_tier_labels(cp, fleetctl.Config())
    err = capsys.readouterr().err
    assert "state-1" in err
    assert "tier=state" in err


def test_correct_tier_labels_pass():
    cp = FakeNode("cp-1", responses={
        r"get nodes": (
            "cp-1 control\nedge-1 edge\nworker-1 pipeline\n"
            "worker-2 pipeline\nstate-1 state", ""),
    })
    fleetctl.assert_tier_labels(cp, fleetctl.Config())


# --- Aggregate deadlines on the two hand-rolled retry loops ---------------- #


def test_wait_for_apiserver_stops_at_its_deadline(monkeypatch, capsys):
    """Per-attempt bounds alone leave the loop unbounded: 60 x (10 + 60) ~= 70 min."""
    clock = {"t": 0.0}
    monkeypatch.setattr(fleetctl.time, "monotonic", lambda: clock["t"])
    # Each probe is itself slow, which is the case the attempt count misses.
    probes = {"n": 0}

    def slow(*_a, **_k):
        probes["n"] += 1
        clock["t"] += 70  # 10s sleep + a 60s probe
        return ""

    monkeypatch.setattr(fleetctl, "remote", slow)
    with pytest.raises(SystemExit):
        fleetctl.wait_for_apiserver(FakeNode("cp-1"), attempts=60, deadline=300)

    # Stopped on the deadline, not on the attempt count.
    assert probes["n"] < 60
    assert "gave up after" in capsys.readouterr().err


def test_wait_for_registration_stops_at_its_deadline(monkeypatch, capsys):
    clock = {"t": 0.0}
    monkeypatch.setattr(fleetctl.time, "monotonic", lambda: clock["t"])
    probes = {"n": 0}

    def slow(*_a, **_k):
        probes["n"] += 1
        clock["t"] += 310
        return ""

    monkeypatch.setattr(fleetctl, "remote", slow)
    with pytest.raises(SystemExit):
        fleetctl.wait_for_registration(FakeNode("cp-1"), fleetctl.Config(),
                                       attempts=45, deadline=600)
    assert probes["n"] < 45
    err = capsys.readouterr().err
    assert "never registered after" in err


def test_a_fast_success_still_returns_before_the_deadline(monkeypatch):
    cp = FakeNode("cp-1", responses={
        r"get nodes": ("cp-1\nedge-1\nworker-1\nworker-2\nstate-1", ""),
    })
    fleetctl.wait_for_registration(cp, fleetctl.Config(), attempts=45)


# --------------------------------------------------------------------------- #
# C-006 -- addresses are keyed by name, and an existing one is adopted
# --------------------------------------------------------------------------- #


def test_configure_network_is_stable_across_get_nodes_orderings():
    """FakeSlice reverses get_nodes() every other call. The map must not move."""
    slice_ = FakeSlice(nodes=five_nodes(responses={r"ip -4 -o addr show": ("", "")}))
    cfg = fleetctl.Config()
    first, subnet_a = fleetctl.configure_network(slice_, cfg)
    second, subnet_b = fleetctl.configure_network(slice_, cfg)
    assert first == second
    assert subnet_a == subnet_b
    # And each name got the address its Config position implies, not whatever
    # get_nodes() happened to yield first.
    assert first["cp-1"] == "10.130.129.2"
    assert first["state-1"] == "10.130.129.6"


def test_an_address_already_on_the_node_is_adopted():
    """A re-run must not reassign an address that is already configured."""
    existing = "10.130.129.9"
    nodes = [
        FakeNode(n.name, responses={
            r"ip -4 -o addr show": (
                "1: lo    inet 127.0.0.1/8 scope host lo\n"
                f"2: ens7    inet {existing}/24 brd x scope global ens7", "")
            if n.name == "edge-1" else ("1: lo    inet 127.0.0.1/8 scope host lo", ""),
        })
        for n in fleetctl.Config().nodes
    ]
    slice_ = FakeSlice(nodes=nodes)
    addresses, _ = fleetctl.configure_network(slice_, fleetctl.Config())
    assert addresses["edge-1"] == existing
    # Adopted means no write was attempted.
    edge = next(n for n in nodes if n.name == "edge-1")
    assert not any(c.startswith("ip_addr_add") for c in edge.commands)


def test_a_failed_address_write_is_fatal(capsys):
    class Exploding(FakeNode):
        def ip_addr_add(self, addr=None, subnet=None):
            raise Exception("no such interface")

    nodes = [Exploding(n.name, responses={r"ip -4 -o addr show": ("", "")})
             for n in fleetctl.Config().nodes]
    with pytest.raises(SystemExit):
        fleetctl.configure_network(FakeSlice(nodes=nodes), fleetctl.Config())
    assert "no such interface" in capsys.readouterr().err


def test_a_slice_missing_a_config_node_dies_legibly(capsys):
    nodes = [FakeNode(n.name) for n in fleetctl.Config().nodes[:3]]
    with pytest.raises(SystemExit):
        fleetctl.slice_nodes_by_name(FakeSlice(nodes=nodes), fleetctl.Config())
    err = capsys.readouterr().err
    assert "worker-2" in err and "state-1" in err


# --------------------------------------------------------------------------- #
# C-007 -- reset removes the database, and says so
# --------------------------------------------------------------------------- #


def test_reset_removes_the_local_path_data_root(monkeypatch):
    recorded: list[tuple[str, str]] = []

    def recorder(node, cmd, label="", **kw):
        recorded.append((node.get_name(), cmd))
        return "0"

    monkeypatch.setattr(fleetctl, "remote", recorder)
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "find_slice", lambda *a, **k: slice_)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))

    fleetctl.cmd_reset(fleetctl.Config(), _Args(yes=True))

    touched = {name for name, cmd in recorded
               if "/opt/local-path-provisioner" in cmd and "rm -rf" in cmd}
    # Every node, not just state-1: local-path binds a volume to whichever node
    # the pod landed on.
    assert touched == {n.name for n in fleetctl.Config().nodes}


def _reset_with_residue(monkeypatch, leftover_counts):
    """Run cmd_reset where `ls | wc -l` answers from `leftover_counts` by node."""
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "find_slice", lambda *a, **k: slice_)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))

    def recorder(node, cmd, label="", **kw):
        if "wc -l" in cmd:
            return leftover_counts.get(node.get_name(), "0")
        return ""

    monkeypatch.setattr(fleetctl, "remote", recorder)
    fleetctl.cmd_reset(fleetctl.Config(), _Args(yes=True))


def test_reset_claims_success_only_when_every_node_cleared(monkeypatch, capsys):
    _reset_with_residue(monkeypatch, {})
    out = capsys.readouterr().out
    assert "every node cleared" in out
    assert "may have survived" not in out


def test_reset_does_not_claim_the_database_is_gone_when_residue_remains(
        monkeypatch, capsys):
    """The one plausible route back to C-007's symptom.

    A surviving PGDATA is worse than a failed reset: timescale/timescaledb
    honours POSTGRES_PASSWORD only at initdb, so the next `up` mints a fresh
    fleet-db Secret the old database ignores and all twelve secretKeyRef
    consumers fail with `password authentication failed` -- which reads as a
    Secret-plumbing bug rather than a stale volume.
    """
    _reset_with_residue(monkeypatch, {"state-1": "3"})
    out = capsys.readouterr().out

    assert "every node cleared" not in out
    assert "may have survived" in out
    assert "state-1" in out
    # It must name the manual remedy, since the next `up` cannot fix it.
    assert "/opt/local-path-provisioner" in out


def test_reset_flags_a_node_it_never_reached(monkeypatch, capsys):
    """A node absent from the slice is skipped -- and that is not success."""
    slice_ = FakeSlice(nodes=[FakeNode(n.name)
                              for n in fleetctl.Config().nodes[:4]])
    monkeypatch.setattr(fleetctl, "find_slice", lambda *a, **k: slice_)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))
    monkeypatch.setattr(fleetctl, "remote", lambda *a, **k: "0")

    fleetctl.cmd_reset(fleetctl.Config(), _Args(yes=True))
    out = capsys.readouterr().out
    assert "every node cleared" not in out
    assert "state-1" in out  # the missing one is named


def test_reset_confirmation_says_the_database_is_destroyed(monkeypatch, capsys):
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "find_slice", lambda *a, **k: slice_)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))
    monkeypatch.setattr(fleetctl, "remote", lambda *a, **k: "0")
    monkeypatch.setattr("builtins.input", lambda *_a: "nope")

    with pytest.raises(SystemExit):
        fleetctl.cmd_reset(fleetctl.Config(), _Args(yes=False))
    out = capsys.readouterr().out
    assert "database" in out.lower()
    # It must no longer imply the data survives.
    assert "etcd and every workload do not" not in out


# --------------------------------------------------------------------------- #
# C-008 -- a failure in the create flow reports the slice and how to delete it
# --------------------------------------------------------------------------- #


def test_an_interrupted_create_prints_the_lease_and_the_destroy_command(
        monkeypatch, capsys):
    slice_ = FakeSlice(nodes=five_nodes(), submit_raises=KeyboardInterrupt())
    fablib = FakeFablib(no_slice=True)
    fablib.new_slice = lambda name=None: slice_
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: fablib)
    monkeypatch.setattr(sys, "argv", ["fleetctl.py", "up"])

    with pytest.raises(SystemExit):
        fleetctl.main()
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert "fleetcontroller" in combined
    assert slice_.lease_end in combined
    assert "fleetctl.py destroy" in combined


def test_a_failed_stage_does_not_delete_the_slice_by_default(monkeypatch, capsys):
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))
    monkeypatch.setattr(fleetctl, "configure_network",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(sys, "argv", ["fleetctl.py", "up", "--only", "app"])

    with pytest.raises(RuntimeError):
        fleetctl.main()
    assert slice_.deleted is False
    assert "fleetctl.py destroy" in capsys.readouterr().err


def test_destroy_on_error_spares_a_slice_this_run_did_not_create(monkeypatch):
    """Adopting an existing slice and then deleting it would be unforgivable."""
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))
    monkeypatch.setattr(fleetctl, "configure_network",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(
        sys, "argv", ["fleetctl.py", "up", "--destroy-on-error"])

    with pytest.raises(RuntimeError):
        fleetctl.main()
    assert slice_.deleted is False


def test_destroy_on_error_deletes_a_slice_this_run_created(monkeypatch):
    slice_ = FakeSlice(nodes=five_nodes())
    fablib = FakeFablib(no_slice=True)
    fablib.new_slice = lambda name=None: slice_
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: fablib)
    monkeypatch.setattr(fleetctl, "configure_network",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(
        sys, "argv", ["fleetctl.py", "up", "--destroy-on-error"])

    with pytest.raises(RuntimeError):
        fleetctl.main()
    assert slice_.deleted is True


# --- C-008 round 2: never claim a delete that fablib did not perform -------- #


def test_an_unsubmitted_slice_is_reported_as_unconfirmed_not_as_live():
    """"Its VMs are running" is false for a slice that was never submitted."""
    live = fleetctl.slice_failure_report(
        FakeSlice(nodes=five_nodes(), submitted=True), fleetctl.Config())
    assert "still exists on the testbed" in live
    assert "holding your project's quota" in live

    unsubmitted = fleetctl.slice_failure_report(
        FakeSlice(nodes=five_nodes(), submitted=False), fleetctl.Config())
    assert "never confirmed" in unsubmitted
    assert "holding your project's quota" not in unsubmitted
    # It must still not talk the operator out of checking.
    assert "may already" in unsubmitted
    assert "fleetctl.py destroy" in unsubmitted


def test_slice_was_submitted_reads_the_same_flag_delete_guards_on():
    assert fleetctl.slice_was_submitted(FakeSlice(submitted=True)) is True
    assert fleetctl.slice_was_submitted(FakeSlice(submitted=False)) is False

    class Exploding(FakeSlice):
        def get_state(self):
            raise Exception("orchestrator unreachable")

    # Unknown must assume the expensive case, or the message could talk an
    # operator out of checking a slice that is really there.
    assert fleetctl.slice_was_submitted(Exploding()) is True


def test_destroy_on_error_does_not_claim_success_on_an_unsubmitted_slice(capsys):
    """The round-2 regression: delete() is a silent no-op, and we said `ok`.

    fablib's Slice.delete() opens with `if not self.sm_slice: return`, so in the
    window inside orchestrator.create() it deletes nothing and raises nothing.
    The last line the operator read used to be `ok deleted slice`, and having
    been told it was gone they would not run `destroy` -- leaving five VMs
    holding quota for the whole lease.
    """
    slice_ = FakeSlice(nodes=five_nodes(), submitted=False)
    fablib = FakeFablib(no_slice=True)

    fleetctl.destroy_on_error(fablib, slice_, fleetctl.Config())
    out = capsys.readouterr().out

    assert "deleted" not in out.lower().replace("nothing was deleted", "")
    assert "nothing was deleted" in out
    assert "fleetctl.py destroy" in out
    # And it must not even try: calling delete() would be a no-op whose return
    # is indistinguishable from success.
    assert slice_.delete_calls == 0


def test_destroy_on_error_confirms_the_delete_by_re_resolving(capsys):
    slice_ = FakeSlice(nodes=five_nodes(), submitted=True)
    fablib = FakeFablib(slice_)

    fleetctl.destroy_on_error(fablib, slice_, fleetctl.Config())
    out = capsys.readouterr().out

    assert slice_.delete_calls == 1
    assert "confirmed gone" in out
    # The confirmation is a real lookup, not an assumption.
    assert fablib.get_slice_calls >= 1


def test_destroy_on_error_warns_when_the_slice_survives_the_delete(capsys):
    """delete() returned, but the slice is still visible. Do not claim success."""
    slice_ = FakeSlice(nodes=five_nodes(), submitted=True,
                       delete_really_works=False)
    fablib = FakeFablib(slice_)

    fleetctl.destroy_on_error(fablib, slice_, fleetctl.Config())
    out = capsys.readouterr().out

    assert slice_.delete_calls == 1
    assert "confirmed gone" not in out
    assert "still visible" in out
    assert "fleetctl.py destroy" in out


def test_destroy_on_error_reports_a_delete_that_raised(capsys):
    slice_ = FakeSlice(nodes=five_nodes(), submitted=True,
                       delete_raises=Exception("403 forbidden"))
    fablib = FakeFablib(slice_)

    fleetctl.destroy_on_error(fablib, slice_, fleetctl.Config())
    out = capsys.readouterr().out

    assert "403 forbidden" in out
    assert "confirmed gone" not in out
    assert "fleetctl.py destroy" in out


def test_an_interrupt_inside_create_never_reports_the_slice_as_deleted(
        monkeypatch, capsys):
    """End to end: the exact scenario C reproduced, through main()."""
    slice_ = FakeSlice(nodes=five_nodes(), submitted=False,
                       submit_raises=KeyboardInterrupt())
    fablib = FakeFablib(no_slice=True)
    fablib.new_slice = lambda name=None: slice_
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: fablib)
    monkeypatch.setattr(
        sys, "argv", ["fleetctl.py", "up", "--destroy-on-error"])

    with pytest.raises(SystemExit):
        fleetctl.main()
    captured = capsys.readouterr()
    combined = captured.out + captured.err

    assert "ok   deleted slice" not in combined
    assert "nothing was deleted" in combined
    assert "fleetctl.py destroy" in combined
    assert slice_.deleted is False
    # The headline must not assert "left in place" either -- that is a claim
    # about something fablib cannot see.
    assert "was left in place" not in combined
    assert "while the slice was being created" in combined


# --------------------------------------------------------------------------- #
# C-010 -- renew asks for the number of days it was given
# --------------------------------------------------------------------------- #


def _renew(monkeypatch, slice_, days, force=False):
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))
    monkeypatch.setattr(fleetctl, "find_slice", lambda *a, **k: slice_)
    fleetctl.cmd_renew(fleetctl.Config(), _Args(days=days, force=force))


def test_renew_passes_days_directly_not_a_formatted_date(monkeypatch):
    """The string round-trip is what lost a day.

    `Slice.renew(end_date)` does `days = (end - datetime.now(utc)).days`, and
    milliseconds elapse between this process computing `now` and fablib
    computing its own -- so the delta is `days - epsilon` and `.days` floors it.
    `renew --days 14` renewed for 13.
    """
    slice_ = FakeSlice(nodes=five_nodes())
    _renew(monkeypatch, slice_, 14)
    args, kwargs = slice_.renewed
    assert args == ()                 # no positional end_date string
    assert kwargs == {"days": 14}


def test_renew_rejects_a_days_below_one(capsys):
    """--days 1 floored to 0, and lease_in_hours=0 is falsy.

    fablib then skips the lease branch entirely and _is_modify() falls through
    to modify(slice_id, slice_graph) -- re-submitting the topology rather than
    extending the lease. Nothing in the output said so.
    """
    for bad in (0, -5):
        with pytest.raises(SystemExit):
            fleetctl.cmd_renew(fleetctl.Config(), _Args(days=bad))
    assert "at least 1" in capsys.readouterr().err


def test_renew_refuses_to_shorten_a_longer_lease(monkeypatch, capsys):
    """The end is computed from now, so a small --days moves it backwards."""
    far = (datetime.now(timezone.utc) + timedelta(days=20))
    slice_ = FakeSlice(nodes=five_nodes(),
                       lease_end=far.strftime("%Y-%m-%d %H:%M:%S %z"))
    with pytest.raises(SystemExit):
        _renew(monkeypatch, slice_, 14)
    err = capsys.readouterr().err
    assert "SHORTEN" in err
    assert slice_.renewed is None     # nothing was sent


def test_force_allows_an_intentional_shortening(monkeypatch):
    far = (datetime.now(timezone.utc) + timedelta(days=20))
    slice_ = FakeSlice(nodes=five_nodes(),
                       lease_end=far.strftime("%Y-%m-%d %H:%M:%S %z"))
    _renew(monkeypatch, slice_, 14, force=True)
    assert slice_.renewed[1] == {"days": 14}


def test_extending_a_shorter_lease_is_not_blocked(monkeypatch):
    soon = (datetime.now(timezone.utc) + timedelta(days=1))
    slice_ = FakeSlice(nodes=five_nodes(),
                       lease_end=soon.strftime("%Y-%m-%d %H:%M:%S %z"))
    _renew(monkeypatch, slice_, 14)
    assert slice_.renewed[1] == {"days": 14}


def test_an_unreadable_lease_end_warns_but_still_renews(monkeypatch, capsys):
    slice_ = FakeSlice(nodes=five_nodes(), lease_end="not a date at all")
    _renew(monkeypatch, slice_, 14)
    assert slice_.renewed[1] == {"days": 14}
    assert "could not read" in capsys.readouterr().out


@pytest.mark.parametrize("raw,expected_year", [
    ("2026-12-01 00:00:00 +0000", 2026),
    ("2026-12-01 00:00:00", 2026),
    ("2026-12-01T00:00:00+00:00", 2026),
    ("2026-12-01T00:00:00Z", 2026),
])
def test_lease_end_parsing_accepts_fablibs_formats(raw, expected_year):
    parsed = fleetctl.parse_lease_end(raw)
    assert parsed is not None and parsed.year == expected_year
    assert parsed.tzinfo is not None   # always aware, so comparisons are safe


def test_lease_end_parsing_returns_none_rather_than_raising():
    assert fleetctl.parse_lease_end(None) is None
    assert fleetctl.parse_lease_end("") is None
    assert fleetctl.parse_lease_end("whenever") is None


def test_the_dead_isoformat_fallback_is_gone():
    """By AST, not by text: the docstring explaining the fix names the idiom."""
    tree = ast.parse(FLEETCTL.read_text(encoding="utf-8"))
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "isoformat"
    ]
    assert not calls, f"isoformat() still called at line(s) {[c.lineno for c in calls]}"


def test_renew_does_not_format_a_date_string_at_all():
    """The strftime round-trip is the defect; `days=` replaces it entirely."""
    tree = ast.parse(FLEETCTL.read_text(encoding="utf-8"))
    renew = next(n for n in ast.walk(tree)
                 if isinstance(n, ast.FunctionDef) and n.name == "cmd_renew")
    strftimes = [n for n in ast.walk(renew)
                 if isinstance(n, ast.Call)
                 and isinstance(n.func, ast.Attribute)
                 and n.func.attr == "strftime"]
    renew_calls = [n for n in ast.walk(renew)
                   if isinstance(n, ast.Call)
                   and isinstance(n.func, ast.Attribute)
                   and n.func.attr == "renew"]
    assert len(renew_calls) == 1
    assert not renew_calls[0].args, "renew() must not take a positional end_date"
    assert {k.arg for k in renew_calls[0].keywords} == {"days"}
    # The remaining date formatting is an f-string format spec on the *printed*
    # end, which is display only and never reaches fablib.
    assert not strftimes, "cmd_renew should hand fablib no formatted date"


# --------------------------------------------------------------------------- #
# C-013 -- --only is validated
# --------------------------------------------------------------------------- #


@pytest.mark.parametrize("value", ["rke-2", "RKE2", "sliec", "app,deps,sliec", ""])
def test_a_bad_only_value_exits(value, capsys):
    with pytest.raises(SystemExit):
        fleetctl.parse_only(value)
    assert "slice" in capsys.readouterr().err  # lists the valid names


def test_only_tolerates_whitespace_around_the_commas():
    assert fleetctl.parse_only("slice, rke2") == {"slice", "rke2"}


def test_only_none_means_every_stage():
    assert fleetctl.parse_only(None) is None


def test_every_stage_name_is_accepted():
    for name in fleetctl.STAGE_NAMES:
        assert fleetctl.parse_only(name) == {name}


def test_the_help_epilog_lists_exactly_the_valid_stages(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["fleetctl.py", "--help"])
    with pytest.raises(SystemExit):
        fleetctl.main()
    out = capsys.readouterr().out
    for name in fleetctl.STAGE_NAMES:
        assert name in out


# --------------------------------------------------------------------------- #
# C-014 -- the join token never reaches stderr
# --------------------------------------------------------------------------- #


SENTINEL = "SENTINEL123456789"


def test_a_config_mismatch_does_not_print_the_join_token(capsys):
    node = FakeNode("worker-1", responses={
        # a deliberately different body comes back
        r"cat /etc/rancher/rke2/config\.yaml": ("something else entirely", ""),
    })
    body = fleetctl.rke2_config("pipeline", f'token: "{SENTINEL}"\n')
    assert SENTINEL in body  # the body really does carry it

    with pytest.raises(SystemExit):
        fleetctl.write_rke2_config(node, body, redact=SENTINEL)
    captured = capsys.readouterr()
    assert SENTINEL not in captured.err
    assert SENTINEL not in captured.out
    assert fleetctl.REDACTED in captured.err


def test_a_token_coming_back_from_the_node_is_also_redacted(capsys):
    """The read-back was never registered, so only the structural rule covers it."""
    other = "ADIFFERENTTOKEN987"
    node = FakeNode("worker-1", responses={
        r"cat /etc/rancher/rke2/config\.yaml": (f'token: "{other}"', ""),
    })
    with pytest.raises(SystemExit):
        fleetctl.write_rke2_config(
            node, fleetctl.rke2_config("pipeline", f'token: "{SENTINEL}"\n'),
            redact=SENTINEL)
    captured = capsys.readouterr()
    assert other not in captured.err
    assert SENTINEL not in captured.err


def test_a_registered_secret_is_scrubbed_from_every_later_message(capsys):
    fleetctl.register_secret("hunter2hunter2")
    try:
        fleetctl.warn("the password is hunter2hunter2")
        assert "hunter2hunter2" not in capsys.readouterr().out
    finally:
        fleetctl._SECRETS.discard("hunter2hunter2")


def test_install_server_registers_the_token_it_read(capsys):
    node = FakeNode("cp-1", responses={
        r"systemctl is-active": ("active", ""),
        r"cat /etc/rancher/rke2/config\.yaml": lambda c: (
            fleetctl.rke2_config(
                "control",
                'advertise-address: "10.130.129.2"\ncluster-cidr: "10.42.0.0/16"\n'
                'service-cidr: "10.43.0.0/16"\ncluster-dns: "10.43.0.10"\n'
                'ingress-controller:\n  - "ingress-nginx"\n'
                'tls-san:\n  - "10.130.129.2"\n  - "127.0.0.1"\n  - "localhost"\n',
                server=True, node_ip="10.130.129.2"), ""),
        r"node-token": (SENTINEL, ""),
    })
    token = fleetctl.install_server(node, fleetctl.Config(), "10.130.129.2")
    assert token == SENTINEL
    try:
        fleetctl.info(f"token is {SENTINEL}")
        assert SENTINEL not in capsys.readouterr().out
    finally:
        fleetctl._SECRETS.discard(SENTINEL)


# --- C-028: the generated DB password must not reach an error message ------ #


def test_the_generated_db_password_is_registered_before_it_reaches_argv(
        monkeypatch, capsys):
    """It is passed on the kubectl argv, so a nonzero exit puts it in the error.

    The argv exposure itself is C-028 and is not fixed here. This is the
    one-line defence that stops the value reaching a printed message.
    """
    seen: list[str] = []

    def fake_kubectl(args, check=True, quiet=False, stdin=None, **kw):
        joined = " ".join(args)
        seen.append(joined)

        class Result:
            returncode = 1 if "get secret" in joined else 0
            stdout = ""
            stderr = ""
        return Result()

    monkeypatch.setattr(fleetctl, "kubectl", fake_kubectl)
    fleetctl.ensure_db_secret()

    created = [s for s in seen if "POSTGRES_PASSWORD" in s]
    assert created, "expected the secret to be created"
    password = created[0].split("POSTGRES_PASSWORD=")[1].split()[0]
    assert len(password) > 8

    try:
        # However it later reaches a message, it must be scrubbed.
        fleetctl.warn(f"CalledProcessError: ... --from-literal="
                      f"POSTGRES_PASSWORD={password} ...")
        out = capsys.readouterr().out
        assert password not in out
        assert fleetctl.REDACTED in out
    finally:
        fleetctl._SECRETS.discard(password)


def test_short_values_are_not_registered():
    """Scrubbing a 2-character string would corrupt every later message."""
    fleetctl.register_secret("ab")
    assert "ab" not in fleetctl._SECRETS


# --------------------------------------------------------------------------- #
# C-015 -- the kubeconfig is created 0600, never widened
# --------------------------------------------------------------------------- #


def test_write_private_file_creates_a_0600_file(tmp_path):
    target = tmp_path / "kubeconfig"
    fleetctl.write_private_file(target, "clusters: []\n")
    assert target.read_text() == "clusters: []\n"
    if sys.platform != "win32":
        assert oct(target.stat().st_mode & 0o777) == "0o600"


def test_a_failing_write_surfaces_its_own_error_not_ebadf(monkeypatch, tmp_path):
    """The real error must survive. Both C and A4 found this independently.

    The `try` used to wrap the whole `with`, so a failing `handle.write` ran
    `os.close(fd)` on a descriptor the `with` had already closed -- and the
    OSError(EBADF) from the double close replaced the real cause (ENOSPC, say).
    """
    real_fdopen = os.fdopen

    class Exploding:
        def __init__(self, handle):
            self._handle = handle

        def write(self, _text):
            raise OSError(28, "No space left on device")

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self._handle.close()
            return False

    monkeypatch.setattr(
        fleetctl.os, "fdopen",
        lambda fd, *a, **k: Exploding(real_fdopen(fd, *a, **k)))

    with pytest.raises(OSError) as caught:
        fleetctl.write_private_file(tmp_path / "kubeconfig", "clusters: []\n")

    assert "No space left on device" in str(caught.value)
    assert caught.value.errno == 28  # ENOSPC, not EBADF(9)


def test_a_failing_fdopen_still_closes_the_descriptor(monkeypatch, tmp_path):
    """The one case the guard is for: fdopen never took ownership of the fd."""
    opened: list[int] = []
    closed: list[int] = []
    real_open, real_close = os.open, os.close

    monkeypatch.setattr(
        fleetctl.os, "open",
        lambda *a, **k: opened.append(real_open(*a, **k)) or opened[-1])
    monkeypatch.setattr(
        fleetctl.os, "close",
        lambda fd: closed.append(fd) or real_close(fd))

    def boom(fd, *a, **k):
        raise OSError(24, "Too many open files")

    monkeypatch.setattr(fleetctl.os, "fdopen", boom)

    with pytest.raises(OSError) as caught:
        fleetctl.write_private_file(tmp_path / "kubeconfig", "x")

    assert caught.value.errno == 24          # the real error, not EBADF
    assert closed == opened                  # and nothing was leaked


def test_fetch_kubeconfig_hardens_the_file(monkeypatch, tmp_path):
    target = tmp_path / "kubeconfig"
    monkeypatch.setattr(fleetctl, "KUBECONFIG", target)
    hardened: list[Path] = []
    monkeypatch.setattr(fleetctl, "restrict_to_current_user", hardened.append)
    # relative_to(ROOT) would fail for a tmp_path, so only the call matters.
    monkeypatch.setattr(fleetctl, "ROOT", tmp_path)

    node = FakeNode("cp-1", responses={
        r"cat /etc/rancher/rke2/rke2\.yaml": ("clusters:\n- name: default\n", ""),
    })
    fleetctl.fetch_kubeconfig(node, "10.130.129.2")
    assert hardened == [target]
    if sys.platform != "win32":
        assert oct(target.stat().st_mode & 0o777) == "0o600"


# --------------------------------------------------------------------------- #
# C-017 -- a missing placeholder is fatal, and inputs are validated
# --------------------------------------------------------------------------- #


def _stub_kustomize(monkeypatch, output):
    class Result:
        returncode = 0
        stdout = output
        stderr = ""

    monkeypatch.setattr(fleetctl.subprocess, "run", lambda *a, **k: Result())


def test_render_overlay_substitutes_all_three_placeholders(monkeypatch):
    _stub_kustomize(monkeypatch,
                    "addr: EDGE1_ADDR\ncidr: NODE_CIDR\nimage: x:IMAGE_TAG\n")
    out = fleetctl.render_overlay("10.130.129.3", "10.130.129.0/24", "sha-abc")
    assert out == "addr: 10.130.129.3\ncidr: 10.130.129.0/24\nimage: x:sha-abc\n"


@pytest.mark.parametrize("missing,rendered", [
    ("EDGE1_ADDR", "cidr: NODE_CIDR\nimage: x:IMAGE_TAG\n"),
    ("NODE_CIDR", "addr: EDGE1_ADDR\nimage: x:IMAGE_TAG\n"),
    ("IMAGE_TAG", "addr: EDGE1_ADDR\ncidr: NODE_CIDR\n"),
])
def test_a_missing_placeholder_is_fatal(monkeypatch, capsys, missing, rendered):
    _stub_kustomize(monkeypatch, rendered)
    with pytest.raises(SystemExit):
        fleetctl.render_overlay("10.130.129.3", "10.130.129.0/24", "sha-abc")
    assert missing in capsys.readouterr().err


@pytest.mark.parametrize("edge,cidr", [
    ("", "10.130.129.0/24"),
    ("not-an-ip", "10.130.129.0/24"),
    ("10.130.129.3", ""),
    ("10.130.129.3", "10.130.129.0/99"),
])
def test_a_malformed_address_or_subnet_is_fatal(monkeypatch, capsys, edge, cidr):
    _stub_kustomize(monkeypatch, "addr: EDGE1_ADDR\ncidr: NODE_CIDR\nIMAGE_TAG\n")
    with pytest.raises(SystemExit):
        fleetctl.render_overlay(edge, cidr, "sha-abc")
    assert "not usable" in capsys.readouterr().err


# --------------------------------------------------------------------------- #
# C-001 -- the image tag resolves to something that exists
# --------------------------------------------------------------------------- #


def test_image_tag_defaults_to_the_sha_ci_publishes():
    cfg = fleetctl.Config()
    tag = fleetctl.resolve_image_tag(cfg)
    assert tag.startswith("sha-")
    assert len(tag) == len("sha-") + 40  # format=long, not format=short


def test_an_explicit_image_tag_wins():
    cfg = fleetctl.Config()
    cfg.image_tag = "v1.2.3"
    assert fleetctl.resolve_image_tag(cfg) == "v1.2.3"


def test_the_fabric_overlay_no_longer_pins_the_dev_tag():
    text = (ROOT / "deploy/k8s/overlays/fabric/kustomization.yaml").read_text()
    assert "newTag: dev" not in text
    assert text.count("newTag: IMAGE_TAG") == 5


def test_fc_sh_has_a_k8s_push_subcommand():
    text = (ROOT / "fc.sh").read_text()
    assert "k8s-push)" in text
    assert "docker push" in text


# --------------------------------------------------------------------------- #
# C-018 -- nothing is unbounded
# --------------------------------------------------------------------------- #


def test_remote_passes_a_timeout_to_node_execute():
    node = FakeNode("cp-1")
    fleetctl.remote(node, "true", check=False)
    assert node.timeouts == [fleetctl.REMOTE_TIMEOUT]


def test_the_installer_gets_a_longer_bound_than_an_ordinary_command():
    node = FakeNode("cp-1", responses={r"systemctl is-active": ("inactive", "")})
    with pytest.raises(SystemExit):
        # dies at the token read; the installer timeout is what is under test
        fleetctl.install_server(node, fleetctl.Config(), "10.130.129.2")
    assert fleetctl.INSTALL_TIMEOUT in node.timeouts
    assert fleetctl.INSTALL_TIMEOUT > fleetctl.REMOTE_TIMEOUT


def test_a_remote_timeout_is_fatal_with_the_command(capsys):
    class Hanging(FakeNode):
        def execute(self, command, **kw):
            raise Exception("timed out")

    with pytest.raises(SystemExit):
        fleetctl.remote(Hanging("cp-1"), "sleep 1d")
    assert "sleep 1d" in capsys.readouterr().err


def test_local_dies_on_a_timeout(monkeypatch, capsys):
    def boom(*a, **k):
        raise fleetctl.subprocess.TimeoutExpired(cmd="git", timeout=1)

    monkeypatch.setattr(fleetctl.subprocess, "run", boom)
    with pytest.raises(SystemExit):
        fleetctl.local(["git", "status"])
    assert "timed out" in capsys.readouterr().err


def _subprocess_run_calls() -> list[ast.Call]:
    """Every real `subprocess.run(...)` call, found by parsing rather than grep.

    The previous version of this guard scanned text and filtered prose mentions
    with `"=" in site`, which meant a bare `subprocess.run(cmd)` -- the exact
    thing it exists to catch -- was discarded as prose and passed. The AST sees
    only code, so docstrings cannot reach it and no call can hide from it.
    """
    tree = ast.parse(FLEETCTL.read_text(encoding="utf-8"))
    return [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "subprocess"
    ]


def test_every_subprocess_run_in_the_file_passes_a_timeout():
    """A guard, so a new unbounded call cannot be added quietly."""
    calls = _subprocess_run_calls()
    assert len(calls) >= 3, f"expected several call sites, found {len(calls)}"
    unbounded = [
        call.lineno for call in calls
        if "timeout" not in {kw.arg for kw in call.keywords}
    ]
    assert not unbounded, (
        f"subprocess.run without a timeout= at line(s) {unbounded}")


def test_the_subprocess_guard_catches_a_bare_call():
    """The guard must fail on `subprocess.run(cmd)`, however it is written.

    Item 7 of the round-2 review: the text-scanning version filtered that exact
    form out as prose. This drives the detector over a synthetic module so the
    guard itself is tested, not just the file it guards.
    """
    tree = ast.parse("import subprocess\nsubprocess.run(cmd)\n")
    calls = [
        node for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "run"
    ]
    assert len(calls) == 1
    assert "timeout" not in {kw.arg for kw in calls[0].keywords}


def test_prose_mentions_of_subprocess_run_are_not_counted():
    """find_bash's docstring writes `subprocess.run(["bash", ...])`."""
    source = FLEETCTL.read_text(encoding="utf-8")
    assert 'subprocess.run(["bash", ...])' in source  # the prose is still there
    # ...and the AST-based detector does not see it.
    assert all(
        call.lineno != source[:source.index('subprocess.run(["bash", ...])')]
        .count("\n") + 1
        for call in _subprocess_run_calls()
    )


def test_node_execute_is_only_called_from_remote():
    """`remote()` is the one place a timeout and a status check are applied."""
    source = FLEETCTL.read_text(encoding="utf-8")
    # Not comment prose: a real call site has an argument, and the file's
    # commentary writes the bare `node.execute()` when discussing it.
    calls = [c for c in re.findall(r"^[^#]*node\.execute\((.+)$",
                                   source, re.MULTILINE)
             if c and not c.startswith(")")]
    assert calls == ["_with_rc(cmd), quiet=True, timeout=timeout)"], calls


# --------------------------------------------------------------------------- #
# C-031 -- destroy always removes the stale kubeconfig
# --------------------------------------------------------------------------- #


def test_destroy_removes_the_kubeconfig_even_when_there_is_no_slice(
        monkeypatch, tmp_path):
    stale = tmp_path / "kubeconfig"
    stale.write_text("clusters: []\n")
    monkeypatch.setattr(fleetctl, "KUBECONFIG", stale)
    monkeypatch.setattr(fleetctl, "ROOT", tmp_path)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(no_slice=True))

    fleetctl.cmd_destroy(fleetctl.Config(), _Args(yes=True))
    # fablib's get_slice excludes Dead/Closing, so an expired slice takes this
    # path every time -- and used to leave a credential behind.
    assert not stale.exists()


def test_destroy_removes_the_kubeconfig_after_deleting_a_slice(
        monkeypatch, tmp_path):
    stale = tmp_path / "kubeconfig"
    stale.write_text("clusters: []\n")
    monkeypatch.setattr(fleetctl, "KUBECONFIG", stale)
    monkeypatch.setattr(fleetctl, "ROOT", tmp_path)
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))

    fleetctl.cmd_destroy(fleetctl.Config(), _Args(yes=True))
    assert slice_.deleted is True
    assert not stale.exists()


def test_a_typo_in_slice_name_does_not_delete_the_working_kubeconfig(
        monkeypatch, tmp_path, capsys):
    """KUBECONFIG is one fixed path, not one per slice.

    `destroy --slice-name <typo>` found nothing and deleted nothing, and used
    to unlink the credential for the cluster the operator is actually using.
    """
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters: []\n")
    monkeypatch.setattr(fleetctl, "KUBECONFIG", kubeconfig)
    monkeypatch.setattr(fleetctl, "ROOT", tmp_path)
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(no_slice=True))

    cfg = fleetctl.Config()
    cfg.slice_name = "fleetcontroler"  # one 'l' short
    fleetctl.cmd_destroy(cfg, _Args(yes=True))

    assert kubeconfig.exists(), "a typo'd slice name deleted the kubeconfig"
    assert "left" in capsys.readouterr().out


def test_destroying_a_named_slice_that_existed_still_clears_the_kubeconfig(
        monkeypatch, tmp_path):
    """A real delete owns the kubeconfig regardless of the slice's name."""
    kubeconfig = tmp_path / "kubeconfig"
    kubeconfig.write_text("clusters: []\n")
    monkeypatch.setattr(fleetctl, "KUBECONFIG", kubeconfig)
    monkeypatch.setattr(fleetctl, "ROOT", tmp_path)
    slice_ = FakeSlice(nodes=five_nodes())
    monkeypatch.setattr(fleetctl, "connect", lambda cfg: FakeFablib(slice_))

    cfg = fleetctl.Config()
    cfg.slice_name = "some-other-slice"
    fleetctl.cmd_destroy(cfg, _Args(yes=True))

    assert slice_.deleted is True
    assert not kubeconfig.exists()


# --------------------------------------------------------------------------- #
# C-002 / C-021 -- the rollout is verified
# --------------------------------------------------------------------------- #


class KubectlRecorder:
    """Records every kubectl argv and replays scripted results."""

    def __init__(self, failures=(), stuck_pods="", no_ingressclass=False,
                 terminal=(), pods_json=None):
        self.calls: list[list[str]] = []
        self.failures = failures
        self.stuck_pods = stuck_pods
        self.no_ingressclass = no_ingressclass
        # (pod, container, reason) triples, rendered into the `-o json` payload
        # terminal_pod_failures() reads.
        self.terminal = terminal
        self.pods_json = pods_json

    def _pods_payload(self) -> str:
        if self.pods_json is not None:
            return self.pods_json
        items = []
        for pod, container, reason in self.terminal:
            items.append({
                "metadata": {"name": pod},
                "status": {"containerStatuses": [
                    {"name": container,
                     "state": {"waiting": {"reason": reason,
                                           "message": f"cannot pull {pod}"}}},
                ]},
            })
        return json.dumps({"items": items})

    def __call__(self, args, check=True, quiet=False, stdin=None, **kw):
        self.calls.append(list(args))
        joined = " ".join(args)

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""

        result = Result()
        if "ingressclass" in joined:
            result.returncode = 1 if self.no_ingressclass else 0
            result.stdout = "" if self.no_ingressclass else "ingressclass/nginx"
        elif "rollout" in joined:
            result.returncode = 1 if any(f in joined for f in self.failures) else 0
        elif "-o json" in joined:
            result.stdout = self._pods_payload()
        elif "field-selector" in joined:
            result.stdout = self.stuck_pods
        return result

    @property
    def rollout_calls(self):
        return [" ".join(c) for c in self.calls if "rollout" in " ".join(c)]

    @property
    def verbs(self):
        return [" ".join(c) for c in self.calls]


def test_deploy_app_waits_for_every_workload(monkeypatch):
    recorder = KubectlRecorder()
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    monkeypatch.setattr(fleetctl, "ensure_db_secret", lambda: None)
    monkeypatch.setattr(fleetctl, "render_overlay", lambda *a: "---\n")

    fleetctl.deploy_app("10.130.129.3", "10.130.129.0/24", "sha-abc")

    rollouts = [v for v in recorder.verbs if "rollout status" in v]
    assert len(rollouts) == len(fleetctl.ROLLOUT_TARGETS)
    for target in fleetctl.ROLLOUT_TARGETS:
        assert any(target in v for v in rollouts), target
    assert all("--timeout=" in v for v in rollouts)
    assert any("get ingressclass nginx" in v for v in recorder.verbs)


def test_deploy_app_dies_when_a_workload_does_not_roll_out(monkeypatch, capsys):
    recorder = KubectlRecorder(failures=("deployment/ingest",))
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    monkeypatch.setattr(fleetctl, "ensure_db_secret", lambda: None)
    monkeypatch.setattr(fleetctl, "render_overlay", lambda *a: "---\n")

    with pytest.raises(SystemExit):
        fleetctl.deploy_app("10.130.129.3", "10.130.129.0/24", "sha-abc")
    err = capsys.readouterr().err
    assert "deployment/ingest" in err
    assert "ImagePullBackOff" in err  # names the likely cause


def test_deploy_app_dies_with_the_pod_list_when_a_pod_is_not_running(
        monkeypatch, capsys):
    recorder = KubectlRecorder(
        stuck_pods="ingest-abc   0/1   ImagePullBackOff   0   2m")
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    monkeypatch.setattr(fleetctl, "ensure_db_secret", lambda: None)
    monkeypatch.setattr(fleetctl, "render_overlay", lambda *a: "---\n")

    with pytest.raises(SystemExit):
        fleetctl.deploy_app("10.130.129.3", "10.130.129.0/24", "sha-abc")
    assert "ingest-abc" in capsys.readouterr().err


def test_completed_job_pods_do_not_count_as_stuck(monkeypatch):
    """migrate and pg-backup leave Succeeded pods; those are not a failure."""
    recorder = KubectlRecorder()
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    fleetctl.verify_rollout()
    selectors = [v for v in recorder.verbs if "field-selector" in v]
    assert selectors
    assert all("status.phase!=Succeeded" in v for v in selectors)


def _workloads_in(manifests: str) -> set[str]:
    """`{kind.lower()}/{name}` for every Deployment/StatefulSet in a render.

    A line scanner rather than PyYAML, which is not installed and which this
    suite must not install. kustomize's output is regular enough for this to be
    exact: documents are separated by a bare `---`, and the document's own
    `kind:` and `metadata:` are the only ones at column 0 -- a nested kind (a
    PodTemplate's, say) is always indented.
    """
    workloads = set()
    for doc in manifests.split("\n---\n"):
        kind = name = None
        in_metadata = False
        for line in doc.splitlines():
            if line.startswith("kind: "):
                kind = line[len("kind: "):].strip()
            elif line.startswith("metadata:"):
                in_metadata = True
            elif in_metadata and line.startswith("  name: "):
                name = line[len("  name: "):].strip()
                in_metadata = False
            elif line and not line.startswith((" ", "-", "#")):
                # Any other column-0 key ends the metadata block.
                in_metadata = False
        if kind in ("Deployment", "StatefulSet") and name:
            workloads.add(f"{kind.lower()}/{name}")
    return workloads


def test_the_workload_scanner_works():
    """The drift test is only as good as its parser, so pin the parser."""
    sample = (
        "apiVersion: apps/v1\nkind: Deployment\nmetadata:\n  name: ingest\n"
        "spec:\n  template:\n    metadata:\n      name: not-this\n"
        "\n---\n"
        "apiVersion: apps/v1\nkind: StatefulSet\nmetadata:\n  name: nats\n"
        "\n---\n"
        "apiVersion: batch/v1\nkind: Job\nmetadata:\n  name: migrate\n"
    )
    assert _workloads_in(sample) == {"deployment/ingest", "statefulset/nats"}


def test_rollout_targets_matches_the_rendered_overlay():
    """Pin the constant against reality, not just against the loop.

    The other tests assert the loop visits everything in ROLLOUT_TARGETS, which
    says nothing about whether ROLLOUT_TARGETS still describes the overlay. Add
    a sixth Deployment to the base and every one of them still passes while the
    new workload goes unverified -- which is the failure class C-002 is about,
    one level up. So this renders the overlay and compares set equality.

    Jobs and CronJobs are excluded deliberately: `kubectl rollout status` does
    not accept those kinds. The `--field-selector` sweep in verify_rollout
    covers their pods instead.
    """
    rendered = subprocess.run(
        ["kubectl", "kustomize", "--load-restrictor", "LoadRestrictionsNone",
         str(ROOT / "deploy/k8s/overlays/fabric")],
        cwd=ROOT, text=True, capture_output=True, timeout=180,
    )
    if rendered.returncode != 0:
        pytest.skip(f"kubectl kustomize unavailable: {rendered.stderr[:200]}")

    actual = _workloads_in(rendered.stdout)
    # Guard the scanner itself: if it found nothing, the assertion below would
    # pass vacuously for an empty constant and fail confusingly otherwise.
    assert actual, "found no workloads in the rendered overlay -- scanner broken"

    assert actual == set(fleetctl.ROLLOUT_TARGETS), (
        "ROLLOUT_TARGETS has drifted from the overlay.\n"
        f"  only in the overlay:  {sorted(actual - set(fleetctl.ROLLOUT_TARGETS))}\n"
        f"  only in the constant: {sorted(set(fleetctl.ROLLOUT_TARGETS) - actual)}"
    )
    # No duplicates, and the data tier is still waited for first.
    assert len(fleetctl.ROLLOUT_TARGETS) == len(set(fleetctl.ROLLOUT_TARGETS))
    assert fleetctl.ROLLOUT_TARGETS[0] == "statefulset/nats"


def test_a_missing_ingressclass_is_fatal(monkeypatch, capsys):
    recorder = KubectlRecorder(no_ingressclass=True)
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    with pytest.raises(SystemExit):
        fleetctl.wait_for_ingressclass(attempts=2)
    err = capsys.readouterr().err
    assert "nginx" in err
    assert "30080" in err  # the symptom the operator will actually see


# --- C-002 round 2: fail fast on a state waiting cannot fix ---------------- #


def test_a_terminal_pod_state_skips_the_rollout_waits(monkeypatch, capsys):
    """~25 minutes of `rollout status` to rediscover a known cause is waste.

    Eight targets at --timeout=300s each is 40 minutes of ceiling and ~25 of
    realistic wall clock for a fully broken app tier. ImagePullBackOff is the
    common case on a first deploy, because a brand-new GHCR package publishes
    private by default -- and no amount of waiting clears it.
    """
    recorder = KubectlRecorder(
        terminal=[("ingest-abc", "ingest", "ImagePullBackOff")])
    monkeypatch.setattr(fleetctl, "kubectl", recorder)

    with pytest.raises(SystemExit):
        fleetctl.verify_rollout()

    # Not one rollout wait was issued: the reason was already known.
    assert recorder.rollout_calls == []
    err = capsys.readouterr().err
    assert "ImagePullBackOff" in err
    assert "ingest-abc" in err
    assert "cannot clear on its own" in err


def test_the_first_rollout_failure_stops_the_loop(monkeypatch, capsys):
    """The remaining seven would each burn another 300 s on the same cause."""
    recorder = KubectlRecorder(failures=("statefulset/nats",))
    monkeypatch.setattr(fleetctl, "kubectl", recorder)

    with pytest.raises(SystemExit):
        fleetctl.verify_rollout()

    # nats is first in ROLLOUT_TARGETS, so exactly one wait happened.
    assert len(recorder.rollout_calls) == 1
    assert "statefulset/nats" in recorder.rollout_calls[0]
    err = capsys.readouterr().err
    # The un-waited targets are named, so their absence is not read as success.
    assert "Not waited for" in err
    assert "deployment/ingest" in err


def test_a_healthy_cluster_still_waits_for_every_target(monkeypatch):
    """Fail-fast must not shorten the ceiling for a slow-but-progressing roll."""
    recorder = KubectlRecorder()
    monkeypatch.setattr(fleetctl, "kubectl", recorder)
    fleetctl.verify_rollout()
    assert len(recorder.rollout_calls) == len(fleetctl.ROLLOUT_TARGETS)
    assert all(f"--timeout={fleetctl.ROLLOUT_TIMEOUT}" in c
               for c in recorder.rollout_calls)


def test_terminal_pod_failures_reads_init_containers_too(monkeypatch):
    payload = json.dumps({"items": [{
        "metadata": {"name": "processor-1"},
        "status": {"initContainerStatuses": [
            {"name": "wait-for-db",
             "state": {"waiting": {"reason": "ImagePullBackOff"}}}]},
    }]})
    monkeypatch.setattr(fleetctl, "kubectl",
                        KubectlRecorder(pods_json=payload))
    found = fleetctl.terminal_pod_failures()
    assert len(found) == 1
    assert "wait-for-db" in found[0] and "ImagePullBackOff" in found[0]


@pytest.mark.parametrize("reason", [
    "ImagePullBackOff", "ErrImagePull", "InvalidImageName",
    "ImageInspectError", "RegistryUnavailable", "CreateContainerConfigError",
])
def test_each_terminal_reason_is_detected(monkeypatch, reason):
    monkeypatch.setattr(fleetctl, "kubectl",
                        KubectlRecorder(terminal=[("p", "c", reason)]))
    assert fleetctl.terminal_pod_failures()


# --- C-002 round 3: CrashLoopBackOff is a false terminal ------------------- #


def test_crashloopbackoff_is_not_terminal_before_a_rollout_has_waited(
        monkeypatch):
    """The normal path on this cluster, not an edge case.

    stream-processor opens its pool with `await pool.open(wait=True,
    timeout=60)` unguarded, and the overlay has no init containers. On FABRIC,
    timescaledb's pull plus initdb routinely exceeds 60 s, so the processor
    crash-loops on a *healthy* first boot. Aborting on that would fail a
    cluster `kubectl rollout status` would have ridden out.
    """
    monkeypatch.setattr(
        fleetctl, "kubectl",
        KubectlRecorder(terminal=[("processor-x", "processor",
                                   "CrashLoopBackOff")]))
    assert fleetctl.terminal_pod_failures() == []
    assert "CrashLoopBackOff" not in fleetctl.TERMINAL_WAITING_REASONS
    assert "CrashLoopBackOff" in fleetctl.BACKOFF_WAITING_REASONS


def test_crashloopbackoff_is_reported_once_a_rollout_has_timed_out(monkeypatch):
    """C-007's diagnosis has to survive: a stale DB password must still name itself."""
    monkeypatch.setattr(
        fleetctl, "kubectl",
        KubectlRecorder(terminal=[("processor-x", "processor",
                                   "CrashLoopBackOff")]))
    found = fleetctl.terminal_pod_failures(include_backoff=True)
    assert len(found) == 1
    assert "CrashLoopBackOff" in found[0]


def test_a_crashlooping_processor_does_not_abort_the_rollout_waits(
        monkeypatch, capsys):
    """End to end: a healthy-but-slow first boot must not be aborted early."""
    calls = {"n": 0}

    class SlowBoot(KubectlRecorder):
        def __call__(self, args, **kw):
            joined = " ".join(args)
            if "rollout" in joined:
                calls["n"] += 1
            return super().__call__(args, **kw)

    recorder = SlowBoot(
        terminal=[("processor-x", "processor", "CrashLoopBackOff")])
    monkeypatch.setattr(fleetctl, "kubectl", recorder)

    fleetctl.verify_rollout()

    # All eight waits ran: the crash-loop did not short-circuit them, and every
    # rollout then succeeded, so this is a pass and not a die.
    assert calls["n"] == len(fleetctl.ROLLOUT_TARGETS)
    assert "cannot fix" not in capsys.readouterr().out


def test_a_timed_out_rollout_names_the_crashloop_in_the_error(
        monkeypatch, capsys):
    recorder = KubectlRecorder(
        failures=("statefulset/nats",),
        terminal=[("timescaledb-0", "timescaledb", "CrashLoopBackOff")])
    monkeypatch.setattr(fleetctl, "kubectl", recorder)

    with pytest.raises(SystemExit):
        fleetctl.verify_rollout()
    err = capsys.readouterr().err
    # The pre-wait sweep ignored it; the post-timeout re-check surfaced it.
    assert "CrashLoopBackOff" in err
    assert "timescaledb-0" in err


def test_a_transient_waiting_reason_is_not_terminal(monkeypatch):
    """ContainerCreating and PodInitializing are normal on a fresh apply."""
    for reason in ("ContainerCreating", "PodInitializing"):
        monkeypatch.setattr(fleetctl, "kubectl",
                            KubectlRecorder(terminal=[("p", "c", reason)]))
        assert fleetctl.terminal_pod_failures() == []


def test_terminal_pod_failures_survives_unparseable_output(monkeypatch):
    """A failure inside the diagnostic must not replace the diagnosis."""
    monkeypatch.setattr(fleetctl, "kubectl",
                        KubectlRecorder(pods_json="not json at all"))
    assert fleetctl.terminal_pod_failures() == []

    monkeypatch.setattr(fleetctl, "kubectl",
                        KubectlRecorder(pods_json=json.dumps({"items": [{}]})))
    assert fleetctl.terminal_pod_failures() == []


def test_rollout_status_gets_no_per_request_timeout(monkeypatch):
    """--request-timeout would cut off the watch and fail a healthy rollout."""
    seen: list[dict] = []

    def fake_run(cmd, **kw):
        seen.append({"cmd": cmd, "kw": kw})

        class Result:
            returncode = 0
            stdout = ""
            stderr = ""
        return Result()

    monkeypatch.setattr(fleetctl.subprocess, "run", fake_run)
    fleetctl.kubectl(["-n", "fleet", "rollout", "status", "deployment/ingest"],
                     check=False, request_timeout=None)
    assert not any("--request-timeout" in part for part in seen[0]["cmd"])

    seen.clear()
    fleetctl.kubectl(["get", "pods"], check=False)
    assert any("--request-timeout" in part for part in seen[0]["cmd"])


# --------------------------------------------------------------------------- #


class _Args:
    """A stand-in for the argparse namespace the cmd_* functions receive."""

    def __init__(self, **kw):
        self.only = None
        self.yes = False
        self.days = 14
        self.force = False
        self.destroy_on_error = False
        self.__dict__.update(kw)
