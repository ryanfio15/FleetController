# findings-C — FABRIC: fleetctl.py, overlay, reproducibility

Reviewer C. Slice: `deploy/fabric/**` (`fleetctl.py` 1,504 lines read end to end), `deploy/k8s/
overlays/fabric/**`. **Static review only. No FABRIC API call of any kind was made** — see Coverage.

Every "how to verify" is executable without FABRIC: `fleetctl.py` imports cleanly without importing
fablib (the `fabrictestbed_extensions` import lives inside `import_fablib()` at :334; module scope
holds only constants and `def`s), so the whole harness is `import fleetctl` + `monkeypatch`. The
recurring stubs are **FakeNode** (`get_name`, `get_management_ip`, `execute(cmd, quiet=True) ->
(stdout, stderr)` driven by a regex→output dict, recording every command in order), **FakeSlice**
(`get_state`, `get_nodes`, `get_network`, `get_lease_end`, `submit`, `renew`, `delete`, each
scriptable), and **FakeFablib** (`get_slice(name=)` returns a FakeSlice or raises
`Unable to find slice …`; `get_random_site(filter_function=)` applies the filter to canned dicts).
Wire in with `monkeypatch.setattr(fleetctl, "import_fablib", lambda: FakeFablibManager)` and
`monkeypatch.setattr(fleetctl, "check_local", lambda **k: None)`.

## HIGH

### C-001 — the five service images are pinned to `:dev`, a tag nothing in the repo can publish
`overlays/fabric/kustomization.yaml:17-30` (applied by `fleetctl.py:1027-1029`)

`fc.sh` builds `:dev` locally and side-loads it into **kind** only; there is no `k8s-load` equivalent
for FABRIC. CI publishes `type=sha,format=long`, `type=ref,event=tag` and `latest` — **never `dev`**.
The kustomization's own comment says "`./fc.sh k8s-push` sets this" and **`k8s-push` does not exist**
(`fc.sh`'s subcommands are `up down nuke ps logs scale scale-processor fault psql verify certs test
k8s-{cluster,deps,build,load,apply,diff,status,verify,scale,psql,logs,up,down}`). On FABRIC the nodes
have nothing pre-loaded, so **all five workloads `ErrImagePull`/`ImagePullBackOff` on a
manifest-unknown tag** — and combined with C-002, `up` prints `==> done` and exits 0 on a cluster
where nothing runs. **This is also the single biggest reproducibility blocker: the pipeline the whole
project demonstrates cannot start.** **(B3 filed the same defect as B-204 from the pull-policy and
`imagePullSecrets` angle; A4 flagged the `newTag: dev` vs `ci.yml:120-122` contradiction.)**

**Fix:** add a `k8s-push` target to `fc.sh` (`docker build` + `docker push
"$IMAGE_PREFIX/$svc:$IMAGE_TAG"` behind `docker login ghcr.io`), and make `fleetctl.py` default the
overlay tag to something resolvable — pass `--image-tag` through to `kustomize edit set image` or
substitute it in `render_overlay()` the way `EDGE1_ADDR` is, defaulting to `git rev-parse HEAD`
(which CI *does* publish as `sha-<full>`). Then document it: `overlays/fabric/README.md:85` currently
says only "Images come from GHCR rather than being side-loaded".

**Verify:** `grep -c 'k8s-push)' fc.sh` returns 0; render the overlay and confirm five `:dev`
references; then `docker manifest inspect ghcr.io/ryanfio15/fleetcontroller/ingest-api:dev` — a
read-only registry call, not FABRIC — and confirm it fails.

### C-002 — `deploy_app` applies 47 resources and checks no rollout, so `up` reports success on a dead cluster
`fleetctl.py:1028-1032, 1175-1177`

`kubectl(["apply","-f","-"], stdin=manifests)` returns, then `ok("manifests applied")`,
`info("give it a minute, then: …")`, `stage("done")`. **No `rollout status`, no `kubectl wait`, no
pod-phase check.** Exit code is 0 whether every pod is Running or every pod is `ImagePullBackOff`
(C-001), `Pending` on a missing tier label (C-005), or `CrashLoopBackOff` on a wrong DB password
(C-007). This is precisely the silent-failure class §14–§15 is organised around ("every pod Running,
every probe green, every handshake fails"); a 30-minute provisioning run ending in `done` but a dead
cluster sends the operator looking at the wrong layer.
**Fix:** after the apply, `kubectl -n fleet rollout status --timeout=300s` for each Deployment and
StatefulSet, an explicit `kubectl get ingressclass nginx` assertion (C-021), and a final
`kubectl -n fleet get pods --field-selector=status.phase!=Running` that `die()`s with the pod list and
a `describe` hint when non-empty.
**Verify:** monkeypatch `fleetctl.kubectl` to a recorder, call `deploy_app(...)`, assert the argv list
contains no `rollout`/`wait` verb today and does after.

### C-003 — `Config.lease_days = 14` is dead code; the slice actually gets FABRIC's 24-hour default
`fleetctl.py:84, 513`

`grep -n 'lease_days'` returns **exactly one line** — the dataclass field.
`submit(wait=True, progress=True)` leaves fablib's `lease_start_time`/`lease_end_time`/
`lease_in_hours` all `None`, so `Slice.submit` passes `lease_end_time=None, lifetime=None` down to
`orchestrator_proxy.create()`, whose documented default is `lifetime: int = 24` **hours**. The author,
the README ("Leases are short relative to a 14-week project") and the dataclass all say 14 days; **the
testbed will reclaim all five VMs and the entire RKE2 cluster the next morning.** The user then
re-runs a command and gets, from fablib, `Exception: Node cp-1 is in state None, cannot execute
command` — a message that says nothing about a lease. `up` does not pre-flight the lease either.
**Fix:** `slice_.submit(wait=True, progress=True, lease_in_hours=cfg.lease_days * 24)`, and add
`--lease-days` to the parser so `cfg.lease_days` and `args.days` (:1483) stop being two independent
copies of `14`.
**Verify:** `FakeSlice.submit(**kwargs)` records its kwargs; `build_slice(FakeFablib(no_slice=True),
Config())` must pass `lease_in_hours == 336`. Today the recorded kwargs are
`{'wait': True, 'progress': True}`.

### C-004 — `remote()`'s `check=True` checks nothing; no remote command's exit status is ever examined
`fleetctl.py:357-371`

`check` solely gates whether the *last line of stderr* is printed as a `warn`. It cannot do more,
because fablib's `Node.execute()` returns only `(stdout, stderr)` — no status code. Every command in
the RKE2 bootstrap that can actually fail is additionally called with `check=False` and its result
discarded: the installer pipe `curl -sfL https://get.rke2.io | sudo sh -` (:819, :842-843),
`systemctl enable --now rke2-server` (:821), `systemctl enable`/`restart rke2-agent` (:847-848), and
all four `ip route replace` calls (:642-653).
`overlays/fabric/README.md:85` itself raises "if the FABRIC VMs turn out to have no usable outbound
internet" — in that case `curl | sh` fails instantly and invisibly, `systemctl enable --now` fails,
and the script then spends **600 seconds** in `wait_for_apiserver` (:748-766, 60 × 10 s) before dying
with "inspect `journalctl -u rke2-server`". **The information needed was on screen at second zero.**
The same pattern makes a failed `ip route replace` indistinguishable from success until the
`ip route get` probe at :654.
**Fix:** `remote()` cannot read a status code, so make it synthesise one — append
`; printf "\n__rc=%s" "$?"` to the command, split the sentinel off the tail of stdout, and when
`check=True` and `rc != 0`, `die()` with the command, the rc and the **full** stderr (not
`splitlines()[-1][:160]`). Then flip the installer and `systemctl` calls to `check=True`.
**Verify:** FakeNode scripted so the curl returns `("", "curl: (6) Could not resolve host")`; assert
`install_server(...)` raises `SystemExit` naming the curl failure. Today it proceeds and FakeNode
records 60 `get --raw /readyz` probes.

### C-005 — a failed agent and an incomplete cluster are both `warn`-and-continue
`fleetctl.py:851-855, 1144-1148`

`install_agent` inspects `systemctl is-active` after `sleep 5` and, on `failed`/`inactive`, emits a
`warn` and returns. The registration loop gives up after 450 s with `warn("not all nodes registered
yet; carrying on -- check `status` later")`. Execution continues straight into `fetch_kubeconfig`,
`install_deps` and `deploy_app`. The failure mode is exactly the one `overlays/fabric/README.md:58-60`
flags as having "no other symptom" — if `state-1` never joins, `nats-0` and `timescaledb-0` stay
**Pending** on `nodeSelector: tier=state` forever, and the visible symptom is ingest-api crash-looping
on a NATS timeout. **Five seconds is also far too short a settle window for an agent that must pull
images and join.**
**Fix:** collect agent failures into a list and `die()` after the loop with every failed node name and
the exact `journalctl` command per node; make the registration loop `die()` rather than `warn` when
`count < len(cfg.nodes)`, listing which names are missing; and additionally assert each node carries
its `tier` label — the data the script already prints at :1151-1154 but never checks.
**Verify:** FakeNode returns `("failed","")` for one agent's `is-active` and `3` for the node-count
probe; `cmd_up --only rke2` must `SystemExit`. Today it completes.

### C-006 — node→address assignment is positional on `get_nodes()` ordering, not keyed by name
`fleetctl.py:533-546`

`available = net.get_available_ips()` returns a purely arithmetic list (fablib builds it as
`[gateway+1, gateway+2, …]`; it has no knowledge of what is already assigned), and the loop does
`for node in slice_.get_nodes(): addr = available.pop(0)`. `Slice.get_nodes()` returns
`list(self.nodes.values())` over a dict rebuilt from the FIM topology on each call — **the ordering is
an implementation detail, not a documented guarantee** — and the script never reads back what is
actually configured on the node.

This breaks the central idempotency claim in §15 ("`up` is idempotent: it reuses a slice"). If the
order shifts, `control_addr` (:1092) and `edge_addr` (:1093) are wrong, and the consequences are
exactly the silent failure the whole `EDGE1_ADDR`-discovery design exists to prevent:
`install_server` rewrites `advertise-address`/`tls-san` and restarts the API server, and
`render_overlay` bakes the wrong IP into `SIM_INGEST_URL` and the ingest certificate's SANs — **every
pod Running, every handshake failing.** `configure_network` runs on `up`, `tunnel` and `kubeconfig`
alike (C-012), so the reshuffle has three entry points.
**Fix:** assign deterministically by name — `for i, node_cfg in enumerate(cfg.nodes): addr =
available[i]` with `by_name[node_cfg.name]` — and before assigning, read the node's current address
with the `ip -4 -o addr show` helper that already exists (`fabnet_iface`, :663-669); if the node
already carries a FABNetv4 address, **adopt it** instead of computing one.
**Verify:** FakeSlice returns the five nodes in one order on the first call and shuffled on the
second; `configure_network` twice must return equal dicts. Today they differ.

### C-007 — `reset` destroys etcd and the DB Secret but leaves PGDATA, so the next `up` mints a password Postgres ignores
`fleetctl.py:944-971, 1314-1315`

`ensure_db_secret` only creates the Secret when absent, minting `secrets.token_urlsafe(24)` each time.
`cmd_reset` removes `/var/lib/rancher/rke2 /etc/rancher/rke2 /etc/rancher/node /var/lib/kubelet` —
**none of which is local-path-provisioner's data root** (`/opt/local-path-provisioner`, the upstream
default in the manifest `fc.sh:221` installs). The `timescale/timescaledb` entrypoint honours
`POSTGRES_PASSWORD` **only at `initdb`**; with an existing PGDATA it is ignored.

`reset` is documented as the recovery path for a mis-CIDR'd cluster and is therefore likely to be run.
Afterwards every consumer of the Secret — migrate, processor, fleet-api, grafana, pg-backup (12
`secretKeyRef` sites) — fails with `password authentication failed for user "fleet"`, which reads as a
Secret-plumbing bug rather than a stale-volume one.
**Fix:** in `cmd_reset`, also `sudo rm -rf /opt/local-path-provisioner` on the state node (its
docstring already says "the datastore has to go"), and **state in the confirmation text that the
database is destroyed** — currently it promises the opposite ("The slice and its VMs survive; etcd and
every workload do not"). Alternatively persist the generated password locally alongside the kubeconfig
and reuse it.
**Verify:** monkeypatch `fleetctl.remote` to a recorder, run `cmd_reset` with `args.yes=True`, and
assert no recorded command touches `/opt/local-path-provisioner`.

### C-008 — the only failure handling in the create flow is a Ctrl-C message; nothing cleans up
`fleetctl.py:1497-1500`

`main()` wraps the dispatch in `try/except KeyboardInterrupt: die("interrupted", "The slice may be
half-built; `status` will say.")`. **Nothing else is caught. There is no `try/finally`, context
manager, signal trap or `atexit` cleanup touching FABRIC resources.** After :513 the slice exists on
the testbed, and there are **fourteen** distinct paths from there to process exit that neither delete
it nor tell the operator how. `KeyboardInterrupt` derives from `BaseException`, so fablib's internal
`except Exception` handlers do not swallow it — Ctrl-C during the 1800-second `submit(wait=True)`
propagates **while the orchestrator continues provisioning server-side.**
**This is the finding most likely to cost real money/quota.** With C-003 unfixed, an abandoned slice
is also invisible after 24 h without ever having been used.
**Fix:** wrap :1077-1173 of `cmd_up` in `try/except BaseException` and in the handler print the slice
state, `get_lease_end()`, and the literal remediation command (`python deploy/fabric/fleetctl.py
destroy`) before re-raising; add an opt-in `--destroy-on-error` that calls `slice_.delete()` on an
exception raised while `should("slice")` was the active stage. At minimum, replace the generic Ctrl-C
text with the same slice-aware block.
**Verify:** `FakeSlice.submit` raises `KeyboardInterrupt`; `main()` with `argv = ["fleetctl.py","up"]`
must print the slice name, its lease end and the destroy command. Today it prints only "interrupted /
The slice may be half-built".

## MEDIUM

- **C-009** `:478-484` — `build_slice` adopts an existing slice in **any** state, warning but not
  stopping, and `cmd_up` then drives a `Dead`, `Closing` or still-`Configuring` slice into
  `wait_ssh()`. Two interacting problems: (i) fablib's `get_slice(name=)` queries with
  `excludes=[Dead, Closing]`, so an expired or tearing-down slice is **invisible** to `find_slice` —
  meaning `build_slice` will instead `new_slice()` + `submit()` a **duplicate slice with the same
  name** while the old one is still releasing resources; (ii) for states that *are* visible —
  `Configuring` (a submit still in flight from an interrupted run), `StableError`, `AllocatedError` —
  the script races or compounds them. fablib also warns that "Dead and Closing slices may have
  non-unique names" and its `get_slice` returns `slices[0]` of however many match. The duplicate-create
  path is how you end up with two slices' worth of VMs billed against one quota. Fix: proceed only for
  `StableOK`/`ModifyOK`; wait (or tell the user to wait) for `Configuring`/`Allocated`; `die()` with
  the `destroy` command for `*Error`/`Closing`/`Dead`. Also surface the lease end here, before any work
  begins.
- **C-010** `:1409-1412` — `cmd_renew` loses a day to integer truncation, and `--days 1` does not renew
  at all: it issues a slice **modify**. The script formats `now + timedelta(days=args.days)` and hands
  the string to fablib's `Slice.renew(end_date)`, which does
  `days = (end - datetime.now(timezone.utc)).days; self.submit(lease_in_hours=days * 24, …)`. Because
  milliseconds elapse between the script's `now` and fablib's, the delta is `args.days - ε` and
  `.days` floors — **`renew --days 14` renews for 13 days.** At `--days 1` it floors to `0`, so
  `lease_in_hours=0` is falsy, fablib's `if lease_in_hours and not lease_start_time…` is skipped,
  `end_time_str` stays `None`, and `_is_modify()` falls through to `modify(slice_id, slice_graph)` —
  **re-submitting the topology instead of extending the lease.** Separately the new end is computed
  from *now*, not from the current lease end, so renewing a slice with 20 days left **shortens** it to
  14. `or end.isoformat()` at :1411 is dead (`strftime` never returns `""`). **The one command whose
  job is to stop the slice disappearing is quietly off by a day, has a value that silently does
  something else entirely, and can shorten what it was asked to extend.** Fix: call
  `slice_.renew(days=args.days)` — fablib accepts `days=` directly and skips the string round-trip;
  reject `args.days < 1`; and read `get_lease_end()` first, refusing to shorten without `--force`.
- **C-011** `:1376-1379` — lease expiry is never surfaced proactively: `status` prints the lease end
  inside a bare `except Exception: pass`, and **no command compares it to now.** `get_lease_end()` is
  the only lease read in the file, and on failure it prints **nothing at all** — so at the moment the
  information matters most, it silently vanishes. `cmd_check`, `cmd_up`, `cmd_kubeconfig` and
  `cmd_tunnel` never read it; there is no "expires in N hours" warning and no threshold. With C-003 the
  real lease is 24 h, so a slice expiring mid-experiment produces no lease-related message anywhere.
  Fix: a `lease_warning(slice_)` helper called at the top of `cmd_up`, `cmd_check`, `cmd_status` and
  `cmd_kubeconfig` that parses the end, prints `expires in Xh Ym`, and `warn`s loudly below 48 h with
  the `renew` command; replace the bare `except` with a `warn` saying the lease could not be read.
- **C-012** `:1091, 1221, 1398` — `configure_network()` mutates all five nodes' addresses and routes on
  **every** run of `up` (including `--only app`), and on `tunnel` and `kubeconfig` too — commands a
  user reasonably expects to be read-only. It calls `iface.ip_addr_add()` and `node.ip_route_add()` per
  node, and `cmd_up` invokes it unconditionally at :1091, **outside any `should(...)` guard**. This
  widens C-006's blast radius to three commands and means a user debugging a tunnel is silently
  re-running network configuration against a working cluster. Fix: split into a pure
  `discover_addresses(slice_, cfg)` that reads addresses off the nodes (`ip -4 -o addr show`, already
  implemented at :663-669) and a separate writer called only under `should("slice")`.
- **C-013** `:1069-1072` — `--only` values are never validated against the known stage names, so a typo
  silently runs nothing and **exits 0 reporting `done`**. The five valid names exist only in the epilog
  prose (:1466-1471), so `--only rke-2`, `--only RKE2`, `--only "slice, rke2"` (the space survives the
  split) and `--only app,deps,sliec` all pass argparse. Worst case still does work: with
  `only={"sliec"}`, `should("slice")` is False so `find_slice` is used, but `configure_network` at
  :1091 still mutates all five nodes (C-012), and then `stage("done")` prints. **`--only` is the
  documented recovery mechanism for "when one step fails and the rest are already done" — a silent
  no-op that claims success during recovery is the worst possible time for it.** Fix: define
  `STAGES = ("slice","rke2","kubeconfig","deps","app")` once, use it for both the epilog and
  validation, strip whitespace per token, `die()` listing valid names on any unknown value.
- **C-014** `:741-745` — the RKE2 cluster **join token is printed in full to stderr** when a config
  read-back mismatches. `write_rke2_config`'s `die()` emits `"Sent:\n" + textwrap.indent(body, "    ")`,
  and for every agent `body` is `rke2_config(tier, extra, …)` where
  `extra = f'server: "https://{control_addr}:9345"\ntoken: "{token}"\n'` (:839). The node token is a
  cluster-admin-equivalent credential — sufficient to join an arbitrary node — and this is the one
  error path that dumps it, at exactly the moment a user is most likely to paste the output into a bug
  report, a chat, or a CI log. *Reporting location only, per guardrail 6.* Fix: pass a
  `redact: str | None` to `write_rke2_config` (or have it diff and print only the differing *keys*) and
  replace the token value with `***` in both the "Sent" and "Got back" blocks.
  **Verify:** FakeNode returns a deliberately different body for `sudo cat /etc/rancher/rke2/config.yaml`;
  call `write_rke2_config(node, rke2_config("pipeline", 'token: "SENTINEL123"\n'))` and assert
  `"SENTINEL123" not in captured_stderr`. Today it is present.
- **C-015** `:869-873` — the fetched kubeconfig, a cluster-admin credential, is created world-readable
  and only then `chmod`ed, and the `icacls` hardening the script already implements for SSH keys is
  **not applied to it**. `KUBECONFIG.write_text(...)` then `try: chmod(0o600) except OSError: pass` —
  on POSIX the file exists at `0644 & ~umask` between the two statements; on Windows `chmod` does not
  touch the ACL, and `harden_key_file` (:1231-1270) exists **precisely because the author knows this**
  ("Windows' OpenSSH reads the ACL, not the mode bits") yet is only called on the three SSH key paths.
  The `except OSError: pass` also swallows a genuine POSIX failure. Fix: create with restrictive
  permissions atomically — `os.open(path, O_WRONLY|O_CREAT|O_TRUNC, 0o600)` — and call the existing
  `harden_key_file(KUBECONFIG)` (factoring its `icacls` half into a reusable
  `restrict_to_current_user()`), with a `warn` rather than `pass` on failure. **Recorded as correct:**
  `kubectl()` at :887 scopes `KUBECONFIG` to the subprocess env and never exports it.
- **C-016** `:401-434` — the pre-submission limit check covers only per-VM **RAM** against a hardcoded
  `10`; it checks neither cores nor disk nor the project's **aggregate** quota, and :427 raises
  `IndexError` on the very path it exists to make legible. (i)
  `oversized = [n for n in cfg.nodes if n.ram > PER_VM_RAM_CAP_GB]` — but `deploy/fabric/README.md:129`
  states cores and disk are governed by `VM.NoLimitCPU`/`VM.NoLimitDisk` separately, so the same
  HTTP-500-with-the-reason-in-`X-Error` failure exists for state-1's 100 GB disk and every 4-core node,
  unguarded. (ii) Nothing compares `cfg.total()` (18 c / 38 GB / 250 GB) against the project's own
  aggregate quota; `pick_site` checks only *site* capacity, a different limit. (iii) When
  `get_project_info` succeeds but returns an empty list, `tags = set()` (:414), the tag check fails, and
  `die()` then evaluates `f"project '{projects[0].get('name')}'"` → **`IndexError: list index out of
  range`**, replacing the carefully written "ask a project lead for the tag" message with a traceback.
  Fix: parameterise the caps (`PER_VM_CAPS = {"ram": 10, "cores": 2, "disk": 100}` with a tag per
  dimension), check all three plus the aggregate, and guard (iii) with `if not projects: warn(...);
  return` before the `die`.
- **C-017** `:995-999` — `render_overlay` only **warns** when a placeholder is missing from the rendered
  output, then applies it anyway, defeating the invariant the whole discovery design exists to enforce.
  `site.yaml:18-20` and `overlays/fabric/README.md:25-27` both promise the opposite: "they are invalid
  on purpose so an unfilled one fails at `kubectl apply` naming the field." Here, a hand-edited
  `site.yaml` carrying a stale address prints one yellow line in a 30-minute scroll and then deploys —
  producing precisely the "every pod Running, every probe green, every handshake fails" outcome quoted
  three times in the repo. `edge_addr` and `node_cidr` are also not validated: an empty string or a
  malformed value from C-006 substitutes cleanly. Fix: `die()` instead of `warn()`; validate inputs
  first with `ipaddress.ip_address(edge_addr)` / `ip_network(node_cidr)`; after substitution assert
  neither placeholder string remains.
- **C-018** whole file — **no `subprocess` call has a `timeout`, and no `node.execute()` passes
  fablib's `timeout=`**, so any hung SSH or `kubectl` stalls the run indefinitely. `grep -n timeout`
  returns exactly one hit — a comment at :557. fablib's `Node.execute()` accepts `timeout=None` (and
  `read_timeout: int = 10`); `remote()` at :365 passes neither. `local()` (:351), `kubectl()` (:891),
  the `fc.sh k8s-deps` subprocess (:936) and `kubectl kustomize` (:983) are all unbounded, and
  `kubectl`'s own default `--request-timeout` is `0`. The two bounded waits in the file are hand-rolled
  retry loops with sleeps; **everything else can hang forever against a flaky shared testbed or a
  tunnel that dropped mid-apply, with no output and no way to tell a hang from slow progress.** Fix:
  pass `timeout=` on every `node.execute()` (short for probes, generous for the installer pipe) and
  every `subprocess.run`, plus `--request-timeout=60s` on `kubectl`; convert
  `subprocess.TimeoutExpired` into a `die()` naming the command.
- **C-019** `:83` — `rke2_version: str = ""` installs from the unpinned `stable` channel, while every
  other component is version-pinned and **this file's behaviour is explicitly coupled to RKE2 v1.36's
  defaults.** `fc.sh:44-53` pins cert-manager, KEDA, metrics-server, ingress-nginx and local-path with
  the comment "Bump these deliberately rather than discovering a new version mid-debug" — the exact
  opposite policy from the most load-bearing version in the stack. Meanwhile :778-783 and
  `ingress-nginx-nodeport.yaml:7-11` encode v1.36-specific facts: that RKE2 defaults to **traefik** and
  writes `rke2-ingress-nginx.yaml` as a disabled stub, and that `ingress-controller: [ingress-nginx]`
  is the fix. When the stable channel moves, the breakage is silent in the way `fc.sh:209-212` already
  describes — "the Grafana Ingress is created, no controller claims it because no class matches, and
  30080 serves nothing with no error anywhere." Fix: set `rke2_version` to the known-good version this
  was written against, keep `--rke2-version` as the override, and record the pin in the README next to
  the others.
- **C-020** `:1093, 1165, 1227` — `"edge-1"` is hardcoded as a dict key and `cfg.control` is positional
  (`nodes[0]`), so the `Config.nodes` edits **both READMEs actively invite** produce a `KeyError`
  traceback. `README.md:110` says "Edit `Config.nodes` in the script to change it" and :131-133 says
  "If your project quota is smaller still, trim `Config.nodes`" — but `addresses["edge-1"]`,
  `by_name["edge-1"]` (twice) and `cfg.control` → `self.nodes[0]` mean renaming, reordering or removing
  a node fails with a bare `KeyError: 'edge-1'` at :1093, or **silently promotes a different node to
  control plane.** `by_name[node_cfg.name]` at :1105/:1113/:1129 has the same exposure if the slice has
  fewer nodes than Config expects — note `cmd_reset` gets this right with `by_name.get(...)` +
  `continue` (:1304-1306), **so the codebase is inconsistent with itself.** A partially-provisioned
  slice (very likely, per the analysis below) also triggers it, turning a recoverable state into a
  traceback. Fix: add `edge` and `state` properties selected by `tier` rather than index, with a
  `__post_init__` validating exactly one `control` and one `edge` tier; replace raw `by_name[...]`
  lookups with a helper that `die()`s naming the missing node and the slice's actual node list.
- **C-021** `:1008-1011` — nothing verifies the `nginx` IngressClass exists after
  `ingress-nginx-nodeport.yaml` is applied, **even though `fc.sh:203-212` documents that its absence
  fails completely silently**: "If that ever stops happening, nothing here fails: the Grafana Ingress is
  created, no controller claims it because no class matches, and 30080 serves nothing with no error
  anywhere. Check `kubectl get ingressclass` before debugging Grafana." The check is written down in
  prose and never executed, and `up` then prints "Grafana, once the tunnel is open:
  http://localhost:30080/grafana" (:1176) regardless. **A documented silent failure with a one-line
  detection, left undetected, and the final line of output asserts something untrue.** Fix: poll
  `kubectl get ingressclass nginx` for up to ~120 s (RKE2's helm-controller needs a moment to
  re-render) and `die()` with the output if it never appears; also confirm the controller Service has
  `nodePort: 30080`.
- **C-022** `overlays/fabric/kustomization.yaml:83-84` + `fleetctl.py:944-951` — sealed-secrets is the
  documented and **plan-mandated** secret mechanism for this overlay (§10: "`kind` → plain, generated;
  `fabric` → sealed-secrets"; §7.3; plus `kubeseal` recipes in two READMEs), but **no component of the
  repo ever installs the controller** — `grep -rni sealed fc.sh Makefile deploy/fabric/` returns a
  single hit, a comment in `fleetctl.py` explaining why it *wasn't* used — and `kubeseal` is not listed
  as a prerequisite anywhere. Worse, if a user follows the instructions and uncomments
  `fleet-db-sealed.yaml`, `deploy_app` **still** calls `ensure_db_secret()` first (:1013), creating an
  unsealed `fleet-db`; the fabric overlay has no `secretGenerator`, so the rendered refs are the
  unhashed name `fleet-db` (verified offline) and **the two mechanisms fight over one object.** Fix:
  either add a pinned sealed-secrets install to `k8s-deps`'s non-kind branch and list `kubeseal` as a
  prerequisite, or amend the plan and both READMEs to record the imperative Secret as the Stage 3
  decision and move the `kubeseal` recipe to a clearly-labelled appendix. Make `ensure_db_secret()`
  skip when a `SealedSecret` named `fleet-db` exists.
- **C-023** `:455-473` — **no retry, backoff or alternate-site fallback anywhere**, and `pick_site`
  chooses at **random**, so `check`'s reported site is not the site `up` will use. That matters because
  inter-node latency is part of the Stage 3 evidence. Once `site` is chosen there is no fallback: if
  the advertisement was stale and `submit` fails (routine on a shared testbed) the script dies and the
  operator must re-run with `--site`, into C-009's adopt-a-broken-slice path. No fablib call in the
  file is wrapped in retry/backoff — `connect`, `get_random_site`, `submit`, `wait_ssh`,
  `post_boot_config`, `get_network`, `get_available_ips`, `node.execute`. `node.execute` *does* inherit
  fablib's own `retry=3, retry_interval=10` for SSH *connection* failures, which is the one place retry
  exists, and it is not the script's. **Recorded as correct:** the filter's capacity keys verify against
  the installed fablib's `Site.to_dict()`, and `get_random_site` returns `None` rather than raising when
  nothing matches, so the `if not site: die(...)` guard at :467 genuinely fires. Note the comparisons
  are strict `>` (:462-464), rejecting a site with exactly enough capacity. Fix: collect candidates with
  `get_random_sites(count=5, filter_function=...)`, try them in order, and on a submit failure delete
  the failed slice and advance; use `>=`; print the full candidate list in `check` so its output
  predicts `up`'s behaviour; add bounded retry-with-jitter around the read-only calls.
- **C-024** `:450` — `find_slice` distinguishes "no such slice" from a real error by **substring-matching
  fablib's exception message**: `if "unable to find slice" in str(exc).lower(): return None`. This
  matches the installed fablib, so it works today, and the docstring's reasoning for not catching bare
  `Exception` is sound. But `requirements.txt` pins `fabrictestbed-extensions>=1.7,<2`: **any patch
  release that rewords that string silently flips the meaning.** The failure direction differs per
  caller and one is bad: `cmd_destroy` (:1419) and `cmd_status` (:1370) would traceback instead of
  reporting "nothing to delete", while `build_slice` (:478) would abort before creating (safe). Fix:
  catch the exception and decide by **querying** instead — `fablib.get_slices()` and match
  `s.get_name() == name` yourself, which also lets you include `excludes=[]` to see `Dead`/`Closing`
  slices (C-009) rather than being blind to them.
- **C-025** `overlays/fabric/site.yaml:38` — the fleet size, "the one number from the outline", is
  hardcoded `replicas: 3` in a committed template, so **`up --only app` silently reverts a scale-up.**
  `overlays/fabric/README.md:83` says `./fc.sh k8s-scale` "works fine against FABRIC with `KUBECONFIG`
  set", and `fc.sh:333-337` acknowledges the scale lasts "until the next `k8s-apply`" — on FABRIC the
  re-apply path is `fleetctl.py up --only app`, which re-renders `site.yaml` and drops `sim-car` back to
  3. Meanwhile `site.yaml:1` says "A template — normally you do not edit this" while :36-38 **requires**
  editing it to reach 50, and that edit also trips C-017's hand-edit warning. **P8's deliverable is
  scaling evidence at 50 vehicles; silently reverting to 3 after a re-deploy invalidates a measurement
  run with no message.** Fix: make the replica count a `Config` field with a `--sims N` flag,
  substituted in `render_overlay` exactly as `EDGE1_ADDR` is (a `SIM_REPLICAS` placeholder), so the
  committed file stays a true template and the fleet size is one CLI number in both environments.
- **C-026** `:1205, 1209` — the printed tunnel command hardcodes `ubuntu@`, which silently becomes wrong
  the moment `--image` is used. `--image` is an exposed flag (:1480) and the login user is
  image-dependent on FABRIC (`rocky`, `centos`, `debian`, …); fablib derives it correctly for its *own*
  SSH (`Node.execute` uses `self.username`), so only the human-facing command is wrong. The user gets
  `Permission denied (publickey)` and — per the script's own analysis at :1236-1242 — **that is the
  single most misleading failure in the flow, indistinguishable from an unregistered key.** Fix: read
  the username off the node (`node.get_username()`); fall back to `ubuntu` with a visible note. Also
  add `FABRIC_BASTION_HOST` (read at :1200) to `fabric_rc.example` — it is currently an undocumented
  env var with a silent default.

## LOW

- **C-027** `README.md:125-132` — the root README's FABRIC quick-start **omits the virtualenv step
  entirely**, so the first command a reader runs fails on a system Python outside fablib's supported
  range (3.14 here). The pointer to `deploy/fabric/README.md` comes *after* the snippet. The trap
  itself is well covered downstream in three independent places (see the reproducibility verdict). Fix:
  add the two-line activation above the quick-start, or change the snippet to
  `.venv-fabric/Scripts/python deploy/fabric/fleetctl.py check`.
- **C-028** `:961-970` — the generated database password is passed on the `kubectl` argv
  (`--from-literal=POSTGRES_PASSWORD={password}`). The `quiet=True` path correctly suppresses the echo
  (:890) and the README's claim that it "never touches disk" holds — but argv is readable by any process
  on the machine for the lifetime of the call, and on Windows it is visible in Task Manager's
  command-line column. **(B3 filed the same as B-224.)** Fix: build the Secret manifest in Python and
  pipe it — `kubectl(["apply","-f","-"], stdin=yaml_body, quiet=True)`; the `stdin` plumbing already
  exists at :886/:893.
- **C-029** `:1050` — `cmd_check` calls `fablib.show_config()`, which prints the project GUID, bastion
  username and credential **paths** to stdout. No secret *values* (token and keys are referenced by
  path), so this is identifiers rather than credentials — but `check` is the command the README tells
  users to run first and whose output they are most likely to paste when asking for help. Fix: print a
  curated summary (project name, site count, bastion reachable y/n) and gate the full `show_config()`
  behind `--verbose`.
- **C-030** `:1159-1168` — `up` **races a 120-second timer** for the operator to open an SSH tunnel in
  another terminal, instead of prompting. It prints the command and immediately enters `wait_for_api()`
  (30 × 4 s). Opening a terminal, pasting a two-line `ssh -J` command and accepting a host key in under
  two minutes is achievable but tight, and failing it aborts a 30-minute run (recoverably — the `die`
  text at :905-912 correctly says `--only deps,app`). Fix: `input("press enter once the tunnel is open
  > ")` before `wait_for_api()`, skipped when stdin is not a TTY.
- **C-031** `:1419-1421` — `destroy` on an already-gone slice **leaves the stale kubeconfig behind**:
  the early `return` for "nothing to delete" precedes the `KUBECONFIG.unlink()` at :1436-1438. Since
  fablib's `get_slice(name=)` cannot see `Dead` slices (C-009), **an expired slice takes this path every
  time** — leaving a credential file pointing at a cluster that no longer exists, which `cmd_status`
  will then try to use. Fix: move the unlink to the end of the function, outside both branches.
- **C-032** dead code and typing debt, in one batch: `Config.lease_days` (:84, C-003); the `f` prefix on
  a string with no interpolation at :654, which also hardcodes the first address of `SERVICE_CIDR`
  instead of deriving it; `or end.isoformat()` at :1411, unreachable; the `cfg` parameter of `connect()`
  (:379) and `tunnel_command()` (:1180), neither of which reads it; `node_tiers()` (:1040-1041), called
  once at :1099 and assigned to `tiers` which is then **never used** (`install_agent` takes
  `node_cfg.tier` directly at :1129); `die()`'s `-> "NoReturn"` annotation (:143) where `NoReturn` is
  never imported — harmless only because `from __future__ import annotations` defers evaluation, and
  papered over with `# type: ignore[valid-type]`; and the `distinct.pop()` truthiness idiom at :1117
  which mutates a set inside a boolean expression. Fix: delete the unused parameters and `tiers`, use
  `cfg.lease_days`, derive the probe address from `SERVICE_CIDR` via `ipaddress`,
  `from typing import NoReturn`, and rewrite the iface check as
  `if len(distinct) != 1 or not next(iter(distinct))`.
- **C-033** `:120-147, 1175` — a 30+ minute provisioning run logs through bare `print()` with **no
  timestamps, no severity, no `logging` module and no transcript.** There is no way after the fact to
  tell whether `submit` took 4 minutes or 25 — which is exactly the quantity the file's docstring admits
  is unknown ("how long post-boot config takes is not something the author could verify"). Separately
  `cmd_up` is ~110 lines spanning all five stages inline; extracting one function per `--only` name
  would both shorten it and let `STAGES` (C-013) be derived from a dispatch table rather than duplicated
  in prose. Fix: keep the pretty helpers but route them through `logging` with an elapsed-time
  formatter, and add a `--log-file` that tees the transcript next to the kubeconfig.

**Not findings — verified correct, recorded so they are not re-raised.** `placement.yaml` is entirely
label-driven (`tier=control|edge|pipeline|state`, **no node names, no site references**) and
`ingress-nginx-nodeport.yaml` is site-agnostic — both are exactly what the brief asked me to check for
and both pass. `kubectl()` scopes `KUBECONFIG` to the subprocess and never exports it.
`write_rke2_config`'s quoted heredoc (`<<'EOF'`) correctly prevents remote expansion, and the
read-back-and-compare is a genuinely good guard. `service_is_active`'s exact last-line comparison
(:708-725) and `rke2_config`'s line-by-line assembly instead of `dedent` (:570-606) are both correct
fixes for real bugs, well explained. `find_bash()` (:189-224) **is portable**: on POSIX
`shutil.which("bash")` returns `/bin/bash`, the `"system32"` test passes, and the three hardcoded
Windows paths at :211-214 are never reached — no portability defect. `harden_key_file`'s `icacls` and
CRLF handling are correctly `win32`-guarded. `pick_site`'s filter keys verify against the installed
fablib's `Site.to_dict()`. The fabric overlay has no `secretGenerator`, so its rendered `secretKeyRef`
names are the unhashed `fleet-db` that `ensure_db_secret` creates — consistent. `deploy_app`'s
unconditional `delete job migrate` / `delete ingress grafana` with `--ignore-not-found` is correctly
idempotent. `.gitignore`'s `deploy/fabric/kubeconfig*` covers the fetched credential. The
single-point-of-failure data tier is ACCEPTED-RISK per §10 and is documented in three places
(`fleetctl.py:1423-1425`, `deploy/fabric/README.md:185-191`, `overlays/fabric/README.md:113-119`) — not
re-reported.

## Partial-failure and orphaned-resource analysis

**The structural fact:** `main()` has exactly one handler, for `KeyboardInterrupt`, and it performs no
cleanup. No `try/finally`, no context manager, no `signal.signal`, no `atexit` hook touching FABRIC
resources (the only `atexit`, :319-326, deletes Windows temp files). **`slice_.submit()` at :513 is a
one-way door:** from that call onward, every exit path leaves the slice and its VMs alive, holding
project quota, until the lease expires — in **24 hours**, not the 14 days the config implies (C-003).

| # | Failure point | Line | Exit mechanism | Left behind | Cleanup? |
|---|---|---|---|---|---|
| 1 | `check_local` missing var/file | 1074 → 232/246 | `die` | nothing | n/a |
| 2 | `connect` auth/expired token | 1075 → 384 | `die` with a good 401/403 hint | nothing | n/a |
| 3 | `find_slice` raises on a reworded fablib message | 1080 → 452 | **uncaught traceback** | nothing | n/a (C-024) |
| 4 | `check_project_limits` over RAM cap | 486 → 426 | `die` naming the tag | nothing | n/a — correctly pre-submit |
| 5 | `check_project_limits`, empty project list | 486 → 427 | **`IndexError` traceback** | nothing | n/a (C-016) |
| 6 | `pick_site` finds no site | 486 → 468 | `die` | nothing | n/a |
| 7 | **`slice_.submit()` fails or times out** | 513 | **uncaught traceback** | **up to 5 VMs + the L3 network, slice in `*Error`/`Configuring`** | **NO** |
| 8 | **Ctrl-C during `submit`** | 513 | `die("interrupted")` | **the create request is already server-side; the slice provisions to completion unattended** | **NO** |
| 9 | `wait_ssh` timeout | 1087 | traceback | **5 VMs** | **NO** |
| 10 | `post_boot_config` fails | 1088 | traceback | **5 VMs** | **NO** |
| 11 | `configure_network`, `get_subnet`/`get_available_ips` returns `None` | 1091 → 536 | `TypeError`/`AttributeError` | **5 VMs** | **NO** |
| 12 | `configure_network`, per-node `ip_addr_add`/`ip_route_add` raises | 540-542 | **swallowed to a `warn`** — and `addresses[name]` is set anyway (:543) | 5 VMs + a node without the address the rest of the run assumes | **NO**, and the run continues on a false premise |
| 13 | `addresses["edge-1"]` / `cfg.control.name` missing | 1092-1093 | `KeyError` | **5 VMs** | **NO** (C-020) |
| 14 | `configure_node_routes` — service CIDR unroutable | 1104 → 656 | `die` with iface + route output (good message) | **5 VMs, partial routes on an arbitrary subset** | **NO** |
| 15 | `install_server` — API server never ready | 1108 → 762 | `die` after **600 s** | **5 VMs + half-installed RKE2 server** | **NO**; 10 minutes burned on a failure visible at t=0 (C-004) |
| 16 | `install_server` — token unreadable | 827 | `die` | **5 VMs + running RKE2 server** | **NO** |
| 17 | **iface-consistency check** | 1117-1123 | `die` | **5 VMs + a fully installed, running RKE2 server** — the check runs *after* `install_server` | **NO**; it is three lines and could run before :1108 |
| 18 | `configure_cni` write fails | 1124 → 703 | `warn` only | canal unpinned → every node crash-loops later | **NO**, continues |
| 19 | `install_agent` — agent `failed`/`inactive` | 1127-1131 → 851 | `warn` only | **partial cluster**, run continues to deploy onto it | **NO** (C-005) |
| 20 | Fewer than 5 nodes register after 450 s | 1144-1148 | `warn` only | **partial cluster**, run continues | **NO** (C-005) |
| 21 | `fetch_kubeconfig` — no usable kubeconfig | 1157 → 868 | `die` | 5 VMs + cluster | **NO**, but fully recoverable via `--only kubeconfig` |
| 22 | `wait_for_api` — tunnel not open in 120 s | 1168 → 905 | `die` with an accurate `--only deps,app` hint | 5 VMs + working cluster | **NO**, cleanly recoverable — **the best-handled failure in the file** |
| 23 | `install_deps` nonzero | 1171 → 940 | `die` | partially installed deps | **NO**, but re-running is idempotent |
| 24 | `deploy_app` — any `kubectl` nonzero | 1008-1028 | **`CalledProcessError` traceback**, not a `die` | partially applied manifests | **NO**; the only step that tracebacks rather than dying cleanly |
| 25 | Everything "succeeds" but no image can be pulled | 1175 | **exit 0, prints `done`** | a fully provisioned, fully non-functional cluster | n/a (C-001 + C-002) |

**Ctrl-C specifically.** Three windows, all bad in different ways. (a) During `submit` (row 8) — the
orchestrator has the request; the slice provisions to completion with nobody watching, and with C-003
it silently expires 24 hours later. (b) Anywhere in rows 9-24 — five VMs survive; the user is told "The
slice may be half-built; `status` will say", which is honest but **offers no command and does not
mention the lease or `destroy`.** (c) At the `input()` prompt in `cmd_destroy` (:1431) or `cmd_reset`
(:1299) — correctly aborts, but reports the same misleading "half-built" text for what was simply a
declined confirmation.

**Cheapest meaningful improvement, in priority order:** (1) move the row-17 iface check above
`install_server`; (2) wrap `cmd_up` :1077-1173 in `try/except BaseException` printing slice state,
lease end and the `destroy` command before re-raising (C-008); (3) make rows 19-20 fatal (C-005);
(4) stop swallowing row 12 (C-006).

## Delete-path safety verdict

**I would trust this script not to destroy the wrong slice.** Targeting is sound and the guard is
better than most.

- **Targeting is by object, not by name pattern.** `cmd_destroy` resolves the slice once via
  `find_slice` → `fablib.get_slice(name=cfg.slice_name)`, then calls `slice_.delete()` on *that
  object*; fablib's `Slice.delete()` passes `slice_object=self.sm_slice`, i.e. it deletes **by resolved
  slice ID**. No prefix match, no substring match, no wildcard, no `delete_all`. fablib's
  `get_slice(name=)` filters `slice_name == name` server-side; the only ambiguity fablib itself
  documents is that `Dead`/`Closing` slices may share names, and it excludes exactly those states from
  name lookups — so the resolved object is unique by construction.
- **A `None` or empty name cannot reach the API.** `Config.slice_name` defaults to `"fleetcontroller"`
  and `main:1488` guards with `if args.slice_name:`, so `--slice-name ""` is falsy and leaves the
  default intact; fablib's `get_slice` raises on `name=None and slice_id=None` rather than matching
  broadly.
- **The confirmation guard is a strong one.** `cmd_destroy:1426-1432` requires the user to **type the
  slice name** — not `y/N` — and prints what will be lost ("All five VMs and every local-path volume go
  with it -- the database included"). `cmd_reset:1294-1300` uses the identical pattern. Typed-name
  confirmation is the right choice for a destructive, hard-to-reverse operation.
- **Nonexistent slice is handled gracefully:** `info("no slice named … -- nothing to delete"); return`,
  exit 0, no traceback.

**Four caveats, none of which changes the verdict.**
1. **`--yes` is a single global flag shared by `destroy` and `reset`** (:1484), and its help text
   advertises only one of them (`"destroy: skip confirmation"`). A user who learned `--yes` from
   `destroy` will bypass `reset`'s guard without realising a guard existed. Fix: separate flags, or at
   minimum amend the help to `"destroy/reset: skip confirmation"`. It is appropriately gated for
   automation otherwise — opt-in, never defaulted.
2. **`--slice-name` applies to every subcommand**, so `destroy --slice-name <someone-elses-slice>
   --yes` deletes that slice without a prompt. That is the user explicitly naming a target, not
   accidental breadth — but combined with (1) it is the one route to an unconfirmed deletion of a slice
   the operator did not mean. Fix: require the typed confirmation whenever `--slice-name` differs from
   the default, regardless of `--yes`.
3. **An expired slice routes `destroy` into a false negative** (C-009/C-024): because fablib excludes
   `Dead`/`Closing` from name lookups, `destroy` on an expiring slice reports "nothing to delete" and —
   because of C-031 — leaves the stale kubeconfig behind. Harmless in the destructive direction;
   confusing in the operational one.
4. **`reset`'s confirmation text is inaccurate**: it promises "The slice and its VMs survive; etcd and
   every workload do not", which reads as though data is preserved. In practice the database *contents*
   survive on disk while the Secret needed to read them does not (C-007) — arguably the worst of both
   outcomes, and not what the prompt describes.

## Reproducibility assessment

**Verdict: no — a competent third party with their own FABRIC account could reach a 5-node RKE2
cluster, but not a working FleetController, and C-001 is the hard stop.** The slice/RKE2 half is
unusually well documented; the application half assumes a GHCR state no documented command can produce.

**Would work as written:** the venv (with the 3.12 warning repeated in three places), `~/.fabric_rc`
from `fabric_rc.example` (which correctly warns that the parser does literal assignment, that
`$HOME`/`~` are not expanded, and that an empty value beats a placeholder), the two keypairs with the
no-passphrase requirement, the Windows `icacls` note, the "tokens expire, that's a 401 not a
misconfiguration" note, the node-layout table with the `VM.NoLimitRAM` explanation, and the tunnel
instructions. The `check`-first design is the right shape for this problem.

**Undocumented prerequisites and manual steps, in the order they bite:**
1. **Images must exist in GHCR under *your* org, and nothing in the repo pushes them** (C-001). **The
   blocker.**
2. **The GHCR org/repo is hardcoded to `ryanfio15` in fifteen places** — all five base manifests and
   both overlays' `images:` blocks. A fork must hand-edit them; `fc.sh`'s `IMAGE_PREFIX` env var does
   not reach the manifests. Fix: have `render_overlay` substitute an `IMAGE_PREFIX` placeholder, or
   document the `kustomize edit set image` loop.
3. **Known trap (b) — newly created GHCR packages publish as PRIVATE by default — is documented
   nowhere, and the manifests provide no `imagePullSecrets` path.** I verified both:
   `grep -rni 'imagePullSecrets|pull secret|private'` returns no hit on this subject, and the rendered
   fabric overlay contains **zero** `imagePullSecrets` and zero `imagePullPolicy` fields. So even after
   fixing (1) and (2), a first-ever push leaves the packages private and all five workloads
   `ImagePullBackOff` with a 401 that `kubectl describe pod` reports as an authorization failure
   against `ghcr.io` — which reads like a tag typo. **`overlays/fabric/README.md:85-87` discusses the
   *opposite* risk ("if the FABRIC VMs turn out to have no usable outbound internet") and so actively
   points the reader away from the real cause.** Fix: a "First deploy: make the GHCR packages public"
   subsection in `deploy/fabric/README.md` (Packages → each package → Package settings → Change
   visibility → Public, five times), plus an optional `imagePullSecrets` path — have `fleetctl.py`
   create a `ghcr` dockerconfigjson Secret from a `GHCR_TOKEN` env var when present, alongside
   `ensure_db_secret`, and patch it onto the five workloads' ServiceAccount. Best of all: have
   `deploy_app` pre-flight one `kubectl run --rm --image=<pinned> --command -- true`, or simply surface
   `ImagePullBackOff` via the C-002 rollout check so the error names itself.
4. **sealed-secrets is mandated by the plan and documented in two READMEs, but the controller is never
   installed and `kubeseal` is never listed as a prerequisite** (C-022).
5. **An SSH tunnel must be open in a second terminal within 120 seconds, mid-run, or `up` aborts** —
   documented, but the timing pressure is not (C-030).
6. **The real lease is 24 hours, not 14 days** (C-003).
7. **`kubectl` and `helm` are required but only listed under the kind section** (`README.md:122`);
   `deploy/fabric/README.md`'s setup section lists neither, though `check_local` enforces `kubectl`
   (:248-251) and `k8s-deps` needs `helm`. Also `git`-for-Windows is a hard requirement on Windows
   (`find_bash`) and is mentioned only inside a `die()` message.
8. **The root README's FABRIC quick-start omits venv activation** (C-027).
9. **Which RKE2 version this was validated against is not recorded** (C-019) — so a reader cannot
   reproduce the environment the v1.36/traefik workarounds were written for.

**Verdict on known trap (a) — the fablib Python range: ADEQUATELY DOCUMENTED.**
`deploy/fabric/README.md:22-53` is genuinely good: it names `py -3.12`, warns that `py -3.12` does not
always bind the version requested, tells the reader to check `python --version` *and*
`cat .venv-fabric/pyvenv.cfg`, gives the `sys.executable` trick to pin it beyond doubt, and explains
that a wrong-interpreter venv "still installs fablib and still imports it — it just takes the failure
later, mid-provision". `requirements.txt:10-11` repeats it, and `import_fablib()` (:338-341) prints the
running interpreter version in the ImportError hint. **Three layers; nobody loses an afternoon.** The
only gap is the root README entry point (C-027).

**Verdict on known trap (b) — GHCR private-by-default: UNDOCUMENTED, and compounded by C-001 into a
hard blocker.** See item 3. **This is the single highest-value documentation fix in my slice.**

## Coverage

Reviewed in full: `deploy/fabric/fleetctl.py` — **all 1,504 lines, read end to end**, with every
subcommand and every `die`/`warn`/early-return path in the create flow traced individually;
`deploy/fabric/README.md` (192), `fabric_rc.example` (36), `requirements.txt` (13); all five
`overlays/fabric/*` files, rendered offline to 2,181 lines / 47 resources via `kubectl kustomize
--load-restrictor LoadRestrictionsNone` (matches the inventory baseline) and inspected for
placeholders, image references, pull policy/secrets and secret-name consistency.

Read as supporting context (other reviewers' slices; no findings filed against them except where
`fleetctl.py` depends on their behaviour): `fc.sh` (notably `k8s-deps`, `k8s-apply`,
`k8s-build`/`k8s-load`, and the version pins), `.github/workflows/ci.yml:95-139` (the `images` job's
tag strategy), `.gitignore`, `README.md:118-137`, `overlays/kind/kustomization.yaml`, and grep-level
checks across `deploy/k8s/base/` for `fleet-db` consumers and `imagePullSecrets`.

**No FABRIC API call of any kind was made.** No slice was created, modified, renewed, queried, listed
or deleted. `fablib` / `fabrictestbed_extensions` was never imported and never invoked. `.venv-fabric/`
was never activated, sourced or executed — **I read several of its files as static text** with
`grep`/`sed` to verify fablib's documented contracts against the installed version, which is what let
me turn five judgement calls into facts: `Slice.submit`'s lease defaults (C-003),
`FablibManager.get_slice`'s `excludes=[Dead, Closing]` and first-match return (C-009, C-024),
`Slice.renew`'s `strptime` → `.days` truncation and its fall-through to `modify()` (C-010),
`NetworkService.get_available_ips`'s purely arithmetic output (C-006), and `Node.execute`'s
`(stdout, stderr)`-only return with an unused `timeout=` parameter (C-004, C-018). **The same reading
let me retract a finding I had drafted:** `get_random_sites` appends `None` rather than raising
`IndexError` on an empty match, so `pick_site`'s `if not site: die(...)` guard does fire correctly.

No kubectl verb other than `kustomize` was used. `KUBECONFIG` never set or exported; `--kubeconfig`
never passed; no kube context configured. `deploy/fabric/fabric_rc.txt` and `deploy/fabric/kubeconfig`
were **never opened** (confirmed present and gitignored via `ls`/`.gitignore` only). No repo file
edited or created; no Docker state touched.

**Could not assess.** (1) **Anything requiring the live testbed:** whether `default_ubuntu_22` is
currently a valid image name, actual site capacity and therefore which site `pick_site` would select,
real `submit`/`wait_ssh`/`post_boot_config` durations, whether fablib's `ip_route_add` still "reported
no error but left no route behind" (the premise of `configure_node_routes`), FABRIC's current real
per-VM caps and project quota values, and the actual default lifetime the orchestrator applies — I
inferred 24 h from `orchestrator_proxy.create`'s `lifetime: int = 24` default and the fact that `None`
is passed through for both `lifetime` and `lease_end_time`. **C-003's *direction* — that `lease_days`
is dead and no lease is ever requested — is certain; only the resulting number is inferred.**
(2) **Whether the five `:dev` images exist in GHCR** — I did not make the `docker manifest inspect`
call; the conclusion rests on reading `ci.yml`'s tag list and confirming `fc.sh` has no push target.
That registry call is read-only and unrelated to FABRIC, so the user can settle it in one command.
(3) `shellcheck`, `ruff`, `mypy`, `pip-audit`, `trivy` all unavailable, so all shell-quoting,
dead-code, typing and dependency-CVE observations are manual, at those tools' level but without their
coverage guarantee. Nothing was installed. (4) **No test exercises `fleetctl.py`** — `tests/unit/`
contains zero reference to `fleetctl`. Given that the module imports without touching fablib, the
`FakeNode`/`FakeSlice`/`FakeFablib` harness sketched at the top would make roughly **two-thirds of
these findings regression-testable offline**, and I would rate adding it the highest-leverage single
change in my slice after C-001.
