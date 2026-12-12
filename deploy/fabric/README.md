# `deploy/fabric/` — provisioning the real cluster

FABRIC is a national research testbed. One script in this directory does the
whole deployment: allocates five virtual machines, networks them, installs an
RKE2 Kubernetes cluster, installs the dependencies, and applies the application.

```bash
python deploy/fabric/fleetctl.py check     # read-only; creates nothing
python deploy/fabric/fleetctl.py up        # everything else
```

`up` is **safe to re-run.** It reuses an existing slice, skips RKE2 where it is
already installed, and re-applies the manifests.

> ### ⚠ Not yet run against the real testbed
>
> The script is written to the documented `fablib` API, but FABRIC-side
> behaviour — site capacity, image names, how long post-boot configuration takes
> — could not be verified without an allocation. **That is what `check` is
> for:** it talks to FABRIC read-only and creates nothing, so a wrong API call
> surfaces there at no cost. Expect to iterate once on the first real run.

Parent: [`deploy/README.md`](../README.md) · The manifests it applies:
[`deploy/k8s/overlays/fabric/`](../k8s/overlays/fabric/README.md)

---

## Contents

| File | What it is | Committed? |
|---|---|---|
| `fleetctl.py` | The whole provisioning tool — about 2,500 lines | Yes |
| `requirements.txt` | `fablib` and its dependencies, pinned | Yes |
| `kubeconfig` | Fetched from the control-plane node | **No — gitignored** |

---

## Table of contents

- [Setup, once](#setup-once)
- [First deploy: publish the images](#first-deploy-publish-the-images)
- [What `up` does](#what-up-does)
- [Node layout](#node-layout)
- [The tunnel](#the-tunnel)
- [`ssh-config`](#ssh-config-the-same-thing-written-down)
- [Why the inline command is quoted the way it is](#ssh_quoting)
- [When a stage is slow or fails](#when-a-stage-is-slow-or-fails)
- [Afterwards, and leases](#afterwards-and-leases)
- [Two values you do not supply](#two-values-you-do-not-supply)
- [Secrets](#secrets)
- [Deliberate single point of failure](#deliberate-single-point-of-failure)
- [Command reference](#command-reference)
- [Gotchas](#gotchas)

---

## Setup, once

### 1. A virtual environment

`fablib` pins a lot of dependencies and supports a narrower Python range than
the newest release. Do **not** install it into system Python, and name the
interpreter explicitly rather than taking whatever `python` happens to be.

```powershell
# PowerShell
py -3.12 -m venv .venv-fabric
.\.venv-fabric\Scripts\Activate.ps1
python -m pip install -r deploy\fabric\requirements.txt
```

```bash
# Git Bash / Linux / macOS
py -3.12 -m venv .venv-fabric       # or python3.12 -m venv .venv-fabric
source .venv-fabric/Scripts/activate
pip install -r deploy/fabric/requirements.txt
```

`source` is a bash builtin — in PowerShell it is `.\...\Activate.ps1`, and a
leading `/` on the path points at the drive root rather than at this directory.
If PowerShell refuses to run the activation script, the execution policy is
blocking it:

```powershell
Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass
```

#### Check the version actually took

```bash
python --version        # must say 3.12.x
cat .venv-fabric/pyvenv.cfg    # names the real base interpreter
```

**`py -3.12` does not always bind the version it is given.** A virtual
environment built on the wrong interpreter still installs `fablib` and still
imports it — it just takes the failure later, **mid-provision**, which is the
most expensive moment for it to happen.

To pin it beyond doubt:

```bash
py -3.12 -c "import sys; print(sys.executable)"   # pass that path to -m venv
```

### 2. The credential bundle

Keep the token, the rc file and both keypairs in **one directory outside the
checkout** — a sibling of it, which is where the script looks first.

FABRIC issues **two separate keypairs**: one for the bastion host and one for
the slivers (the virtual machines). They are not interchangeable, and offering
the wrong one produces a misleading error — see [Gotchas](#gotchas).

The script searches for the bundle in this order:

| Source | Notes |
|---|---|
| `FABRIC_RC` | Names an rc file directly |
| `FABRIC_HOME` | Names the bundle directory |
| A sibling of the checkout | The default, and the recommended layout |

Shell exports win over values in the rc file. A missing rc file produces an
error naming **every location searched**, rather than a generic failure. Paths
inside the rc file that are relative to the home directory resolve into the
bundle; values that are not paths are not turned into paths.

---

## First deploy: publish the images

The FABRIC nodes pull images from the GitHub Container Registry
**anonymously** — there are no image pull secrets in these manifests.

**A brand-new registry package is private by default.** Until you change the
visibility, all five workloads sit in `ImagePullBackOff` and
`kubectl describe pod` reports a **401 authorization failure** against
`ghcr.io`, which reads like a mistyped tag rather than a permissions setting.

```bash
./fc.sh k8s-push     # builds and pushes all five; prints the five direct links
```

Then for each of `ingest-api`, `stream-processor`, `vehicle-sim`, `fleet-api`
and `web-ui`:

> **Packages → the package → Package settings → Danger Zone → Change visibility
> → Public**

Confirm from a logged-out shell:

```bash
docker manifest inspect ghcr.io/<you>/fleetcontroller/ingest-api:<tag>
```

Images are tagged `sha-<full-sha>`, matching what continuous integration
publishes, so a local push and a CI push of the same commit land on the same
name.

---

## What `up` does

| Stage | What happens |
|---|---|
| `slice` | Five virtual machines at one site, one layer-3 FABNetv4 network, addresses assigned and a route to `10.128.0.0/10` |
| `rke2` | The server on cp-1, agents on the other four, each with its `tier=` node label and a TLS subject alternative name covering the tunnel |
| `kubeconfig` | Fetches cp-1's kubeconfig to `deploy/fabric/kubeconfig` (gitignored) |
| `deps` | cert-manager, the certificate CSI driver and KEDA — via `./fc.sh k8s-deps`, so versions are pinned in one place |
| `app` | Generates the database Secret, renders the FABRIC overlay, applies it, asserts the `nginx` IngressClass exists, and waits for every Deployment and StatefulSet to roll out. **A pod that is not `Running` fails the stage and prints the pod list.** |

Run one stage at a time:

```bash
python deploy/fabric/fleetctl.py up --only deps,app
```

Valid stage names are `slice`, `rke2`, `kubeconfig`, `deps` and `app`. A typo is
**refused** rather than silently matching nothing, and the help text lists
exactly the valid stages.

### The RKE2 version is pinned

The `rke2` stage installs a **fixed** version of RKE2 — Rancher's Kubernetes
distribution — rather than whatever is newest. The version is
`v1.36.7+rke2r1`, and the pin lives in one place: `deploy/fabric/fleetctl.py`.

Why pin at all? Left to itself, the RKE2 installer follows a moving target
called the `stable` channel. "Stable" does not mean "unchanging" — it means
"whatever Rancher currently recommends", and that pointer moves on its own
schedule. It did move, and `up` stopped working from one day to the next
**without a single line of this repository changing**. Pinning removes that
whole class of surprise: two people running the same commit, months apart, now
get the same Kubernetes version.

You can override the pin with `up --rke2-version VERSION`. Be careful with it.
Anything newer than v1.36 currently breaks the cluster outright — not subtly,
but completely, with the server refusing to start at all. The reason and the
error message are in the [Gotchas](#gotchas) table below. If you do not have a
specific reason to override it, do not.

The pinned version is not a guess. It was confirmed working on a real
five-node FABRIC slice: all five machines joined, reported `Ready`, and carried
the correct tier labels.

### Safety behaviours worth knowing

The script is unusually careful about partial failure, because a half-created
slice costs real allocation:

| Behaviour | Why |
|---|---|
| A failed stage does **not** delete the slice by default | So you can inspect it. `--destroy-on-error` opts in. |
| `--destroy-on-error` spares a slice this run did not create | It will not delete something you were already using |
| An interrupted create prints the lease and the destroy command | So an orphan is never silently left behind |
| An unsubmitted slice is reported as **unconfirmed**, not as live | Claiming it is live when the submission did not land is worse than admitting uncertainty |
| Creating is refused while a same-named slice is **closing** | A teardown in progress would otherwise collide with the new allocation |
| Duplicate slices after a create are reported loudly | Two slices with one name is a state nobody wants to discover later |
| Every remote command has a timeout | A hung installer would otherwise block forever |
| Join tokens and generated passwords are scrubbed from every message | Including ones that come back from a node |

---

## Node layout

Edit `Config.nodes` in the script to change it.

| Node | `tier` | Cores | RAM | Disk | Runs |
|---|---|---|---|---|---|
| cp-1 | `control` | 4 | 8 GB | 50 GB | Control plane |
| edge-1 | `edge` | 2 | 4 GB | 20 GB | ingest (NodePort 30443) |
| worker-1 | `pipeline` | 4 | 8 GB | 40 GB | processor, simulators, Grafana |
| worker-2 | `pipeline` | 4 | 8 GB | 40 GB | ″ |
| state-1 | `state` | 4 | 10 GB | 100 GB | NATS, TimescaleDB, migrate, pg-backup |
| **Total** | | **18** | **38 GB** | **250 GB** | |

### ⚠ The 10 GB RAM cap

state-1 would rather have 16 GB, but **a project without the `VM.NoLimitRAM`
tag is capped at 10 GB per virtual machine** — and the orchestrator **refuses
the entire slice** rather than trimming it, with an HTTP 500 "Internal Server
Error" whose real reason appears only in the response's `X-Error` header.

`check` reads your project's tags and fails early **naming the tag**, so that
refusal is legible before anything is submitted. Ask a project lead for the tag
if you want the full sizing. Cores and disk are governed by `VM.NoLimitCPU` and
`VM.NoLimitDisk` separately.

If your quota is smaller still, trim `Config.nodes` — **the tiers are what the
overlay pins to, not the sizes.** `check` reports the request and finds a site
with capacity before anything is created.

---

## The tunnel

FABRIC has no cloud load balancer, so external entry is a NodePort reached
through the bastion host. The fetched kubeconfig already points at
`127.0.0.1:6443`, which is exactly what a tunnel wants.

**Each hop needs a different key**, and `ssh -i` sets one identity for the whole
invocation. So the tunnel uses a `ProxyCommand` rather than `-J`, giving each
hop its own `-i`:

```bash
python deploy/fabric/fleetctl.py tunnel     # prints both commands, filled in
```

| Tunnel | Forwards | For |
|---|---|---|
| cp-1 | `6443` | `kubectl` |
| edge-1 | `30080` | The browser: the web interface, the read API, Grafana |

Management addresses on FABRIC are **IPv6**, which is why the commands contain
`[%h]` — without the brackets the inner `ssh` reads the address's last group as
a port number.

### `ssh-config`: the same thing, written down

Much easier, on every platform:

```bash
python deploy/fabric/fleetctl.py ssh-config              # writes the bundle's config
python deploy/fabric/fleetctl.py ssh-config --include    # also updates your own config
python deploy/fabric/fleetctl.py ssh-config --dry-run    # writes nothing
```

It verifies both keys first, then writes `Host fleet-<node>` entries. After
that:

```bash
ssh -F <bundle>/.ssh/config -N fleet-cp-1
ssh -F <bundle>/.ssh/config -N fleet-edge-1
# or simply `ssh -N fleet-cp-1` if you used --include
```

Everything in the generated block is there for a reason:

| In the block | Reason |
|---|---|
| One `Host fleet-<node>` per node, plus `Host fleet-bastion` | Lets each hop use `ProxyJump fleet-bastion` instead of a nested `ProxyCommand`, so each hop brings its own `IdentityFile` and **no command line is quoted anywhere** |
| `IdentitiesOnly yes` | Otherwise `ssh` walks the agent and every default key first, and can exhaust `MaxAuthTries` before offering the right one — `Too many authentication failures`, for a key that is present and valid |
| A dedicated `known_hosts.fleetctl` plus `StrictHostKeyChecking accept-new` | A rebuilt slice reuses management addresses with **new host keys**. Against your own `known_hosts` that is `REMOTE HOST IDENTIFICATION HAS CHANGED` — a message about an attack, for something that happens on every `up`. Delete that one file if it ever does complain. |
| The block is fenced by `# >>> fleetctl ... >>>` markers, at the **top** of the file | Everything outside the markers is preserved, and the previous file is copied to `config.fleetctl.bak`. It goes **first** because SSH configuration is first-value-wins: a `Host *` section above it would override these identity files, and the symptom is `Permission denied (publickey)` against a configuration that reads correctly. |
| Both files live in the bundle's `.ssh/` | The same tree as the keys. `FLEETCTL_SSH_CONFIG` overrides the location outright; without a locatable bundle the command **stops** rather than quietly falling back to your personal configuration. |

The write is idempotent: a second run reports no change, takes no backup when
nothing changed, and refuses to write a half-filled entry or to proceed when no
node has an address yet.

<a id="ssh_quoting"></a>

### Why the inline command is quoted the way it is

This is the single most platform-sensitive part of the project, so the reasoning
is recorded rather than left to be rediscovered.

| Choice | Reason |
|---|---|
| Outer arguments in `"..."` | `cmd.exe` does not treat `'` as a quote character, so single-quoted paths arrive with the quotes still in them. `"` is understood by all five shells involved. |
| Nested arguments in `'...'` on POSIX, **bare on Windows** | The `ProxyCommand=` value is itself inside `"..."`, so reusing `"` would end it early. On Linux the hop runs through `/bin/sh -c`, which strips the `'`. **Win32 OpenSSH runs it through `cmd.exe`, which does not** — so the quotes reach the inner `ssh` as part of the values and both halves fail at once: `Identity file 'C:/.../fabric-bastion-key' not accessible: No such file or directory` and `remote username contains invalid characters`. Both messages are literally true; **neither mentions quoting.** |
| A path containing a space, on Windows | **Cannot be expressed inline at all** — there is no nested quoting that survives `cmd.exe` *and* the outer shell. The script says so in a comment and points at `ssh-config`, where quoting is OpenSSH's own job. |
| `~` expanded and `\` converted to `/` before printing | No shell expands `~` inside quotes. Win32 OpenSSH accepts forward slashes, whereas a backslashed path pasted into Git Bash or WSL has its separators eaten as escapes. |

---

## When a stage is slow or fails

`up` prints a failing command's own output, but **nothing survives a run still
in flight or one you interrupted** — the installer writes no log of its own.

To read what RKE2 left on the nodes, from a second terminal, while `up` keeps
going:

```bash
python deploy/fabric/fleetctl.py logs                      # all five nodes
python deploy/fabric/fleetctl.py logs --node cp-1 --lines 200
```

Read-only, mutates nothing, and needs no tunnel — it goes over the bastion the
way `up` does. Per node it reports:

- the installer's temporary directory — **its size is the download in
  progress**; unchanged between two runs means a **stalled** transfer, not a
  slow one;
- whether the binary landed;
- what systemd makes of `rke2-server` or `rke2-agent`;
- that unit's journal, plus the kubelet's log.

### Rough timings

The `rke2` stage takes **15–25 minutes**. Each node downloads the roughly 200 MB
release tarball separately and the four agents install one at a time, so most of
that is transfer.

`waiting for the API server` prints **only on success** and has its own
15-minute ceiling. **Silence there is expected**, not a hang.

---

## Afterwards, and leases

```bash
export KUBECONFIG=deploy/fabric/kubeconfig
./fc.sh k8s-status
./fc.sh k8s-verify        # the Stage 0 exit criterion, on FABRIC
```

Grafana: <http://localhost:30080/grafana/d/fc-fleet-overview>

### ⚠ Leases expire, and the default is 24 hours

**FABRIC's own default lease is 24 hours**, so a slice created without asking is
reclaimed — virtual machines and cluster together — the next morning. `up`
requests **14 days** explicitly.

```bash
python deploy/fabric/fleetctl.py up --lease-days 7
python deploy/fabric/fleetctl.py renew --days 14   # defaults to --lease-days
python deploy/fabric/fleetctl.py destroy           # confirms first
```

`renew` refuses to **shorten** a longer lease unless you pass `--force` — a
guard against turning a comfortable 14-day allocation into a one-day one by
running the command with a stale argument. Extending a shorter lease is never
blocked, and an unreadable lease end warns but still renews.

`destroy` confirms first, states plainly that the database is destroyed, and
removes the kubeconfig — including when there was no slice, so a stale
kubeconfig cannot linger and point at nothing. A typo in the slice name does
**not** delete the working kubeconfig.

---

## Two values you do not supply

The Kubernetes overlay needs edge-1's address and the FABNetv4 subnet.
**`fleetctl.py` reads both back from the live slice** and substitutes them into
the rendered manifests, leaving `site.yaml` as a committed template.

That is deliberate rather than merely convenient. Typing edge-1's address by
hand is how you get a cluster where **every pod is `Running`, every probe is
green, and every TLS handshake fails** — because the address the simulators dial
is not among the server certificate's subject alternative names. Discovering the
value removes the chance to get it wrong.

The same applies to the image tag, substituted from `git rev-parse HEAD` unless
`--image-tag` overrides it.

---

## Secrets

`app` generates the database password with `secrets.token_urlsafe` and creates
the Secret directly, so **it never touches disk**. Four passwords are
generated, all different, and the exporter role deliberately gets none:

| Key | Who uses it |
|---|---|
| `POSTGRES_PASSWORD` | The `fleet` superuser, which owns the tables |
| `FLEET_WRITER_PASSWORD` | The `fleet_writer` role — the stream processor |
| `FLEET_API_PASSWORD` | The `fleet_api` role — the read API |
| `GRAFANA_RO_PASSWORD` | The `grafana_ro` role — the Grafana datasource |

These four names must match the ones in
[`deploy/k8s/overlays/kind/secret.env.example`](../k8s/overlays/kind/secret.env.example)
exactly, because the database migration script sets each role's password from
the variable of that name. A test compares the two lists and fails if either
side gains a key on its own — see the second note under
[Gotchas](#gotchas) for what happened the last time they drifted apart.

An existing complete Secret is left alone; an older incomplete one is
**completed without touching the superuser password**; a partially completed one
gains only what it lacks; and an unreadable one is **not patched blind**. Every
generated password is registered for scrubbing **before** it can reach a process
argument list.

The trade-off is that the manifests are not reproducible from the repository
alone. If you want that instead, seal the Secret and uncomment the entry in the
overlay's kustomization — the commands are in
[that README](../k8s/overlays/fabric/README.md).

---

## Deliberate single point of failure

`nats-0` and `timescaledb-0` pin to state-1 with node-local `local-path`
volumes. **Losing that node means restoring from the backup CronJob**, and
`destroy` takes the database with it.

This is accepted by design: the redundancy story is JetStream replay plus the
nightly backup, **not database replication**. It is worth stating plainly in any
write-up rather than letting a reviewer find it.

---

## Command reference

| Command | What it does |
|---|---|
| `check` | **Read-only.** Verifies credentials, project tags, quota and site capacity. Creates nothing. |
| `up` | The full provision. Re-runnable. |
| `up --only STAGES` | Run specific stages: `slice`, `rke2`, `kubeconfig`, `deps`, `app` |
| `up --lease-days N` | Lease length. Default 14; FABRIC's own default is 1. |
| `up --image-tag TAG` | Override the image tag |
| `up --rke2-version VERSION` | Override the RKE2 version. Default `v1.36.7+rke2r1`; anything above v1.36 breaks the cluster — see [Gotchas](#gotchas). |
| `logs` | Read RKE2 installation state from the nodes |
| `tunnel` | Print both tunnel commands, filled in |
| `ssh-config` | Write `Host fleet-*` entries into the bundle's SSH configuration |
| `renew --days N` | Extend the lease |
| `destroy` | Delete the slice. Confirms first. |

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| `fablib` imports fine then fails mid-provision | The virtual environment was built on the wrong Python | Check `python --version` and `pyvenv.cfg`; rebuild on 3.12 |
| PowerShell refuses to activate the environment | Execution policy | `Set-ExecutionPolicy -Scope Process -ExecutionPolicy Bypass` |
| HTTP 500 "Internal Server Error" on slice submission | A virtual machine exceeds the 10 GB cap and the whole slice is refused; the reason is only in the `X-Error` header | Run `check` first; request `VM.NoLimitRAM` or trim `Config.nodes` |
| All five workloads in `ImagePullBackOff` with a 401 | The registry packages are private by default | Make all five public |
| `Permission denied (publickey,gssapi-keyex,gssapi-with-mic)` before the second hop | The sliver key was offered to the bastion | One `-i` per hop, or use `ssh-config` |
| `Too many authentication failures` for a valid key | `ssh` offered the agent's keys first | `IdentitiesOnly yes` — `ssh-config` sets it |
| `REMOTE HOST IDENTIFICATION HAS CHANGED` | A rebuilt slice reused a management address with a new host key | Delete `known_hosts.fleetctl` |
| `Permission denied (publickey)` against a configuration that reads correctly | A `Host *` section above the block overrides the identity files | The block must be at the **top**; `ssh-config` puts it there |
| `Identity file '...' not accessible` on Windows | `cmd.exe` passed single quotes through | Use `ssh-config`, or go unquoted |
| A path with a space cannot be made to work inline | It genuinely cannot | Use `ssh-config` |
| An IPv6 address is parsed as having a port | Missing `[%h]` | Add the brackets; `tunnel` does |
| The slice vanishes overnight | FABRIC's default lease is 24 hours | `up` requests 14 days; use `renew` |
| `./fc.sh k8s-apply` refuses | Deliberate on this overlay — it cannot fill the placeholders | `fleetctl.py up --only app` |
| Pods `Pending` with no other symptom | A node is missing its tier label | `kubectl get nodes -L tier` |
| The `rke2` stage seems hung | 15–25 minutes is normal; most of it is transfer | `fleetctl.py logs`; an unchanging temp directory means stalled |
| `no matches for kind ScaledObject` | KEDA's definitions are not established yet | `deps` waits for them |
| The `rke2` stage dies at `systemctl enable --now rke2-server`, and the node logs `level=fatal msg="ingress-nginx is no longer supported as a standalone ingress controller..."` over and over as systemd restarts it | The RKE2 version is above v1.36 — either `--rke2-version` was passed, or the pin in `deploy/fabric/fleetctl.py` was raised. v1.37 removed the setting this project relies on | Use the pinned `v1.36.7+rke2r1`. Do not override it. See the note below |
| `couldn't find key FLEET_API_PASSWORD in Secret fleet/fleet-db-<hash>`, after an earlier line that read `generated the fleet-db secret with 3 password(s)` and looked like success. fleet-api pods sit in `CreateContainerConfigError` and the database migration Job fails | The generated Secret was one password short. On FABRIC the Secret is created by `fleetctl.py` rather than read from a file, so the usual `secret.env` completeness check never runs on this path | Already fixed — the Secret now carries four passwords. On an older cluster, re-run `up --only app`; it completes an existing Secret without touching the superuser password |

**More on the ingress-nginx fatal.** RKE2 v1.37 dropped support for asking it
to install `ingress-nginx` on its own. This project asks for exactly that,
because its one web route and its port mapping are written for ingress-nginx.
On v1.37 the server does not quietly ignore the request — it treats it as a
fatal error and exits immediately, so systemd keeps restarting it and you
never get a cluster at all. Pinning to v1.36.7 avoids this. Moving off v1.36
one day is possible, but it means rewriting the ingress manifests for a
different controller (traefik) first; see
[`deploy/k8s/overlays/fabric/README.md`](../k8s/overlays/fabric/README.md).

**More on the missing password.** The local `kind` environment builds this
Secret from a `secret.env` file, and a check refuses to apply if a key is
missing. FABRIC does not use that file — `fleetctl.py` generates the passwords
itself — so that check never ran here, and the only visible clue was a count
in a success message. The two environments are now kept in step by a test that
compares both lists and fails if either one gains a key alone.

---

## Related reading

- [`deploy/k8s/overlays/fabric/README.md`](../k8s/overlays/fabric/README.md) — the manifests this applies, the placeholders and the tier pinning
- [`deploy/k8s/README.md`](../k8s/README.md) — the verification list and the manifest gotchas
- [`deploy/README.md`](../README.md) — all three environments compared
- [`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §10 — the node layout and the accepted single point of failure
- [`tests/README.md`](../../tests/README.md) — `test_fleetctl.py` covers this script extensively
