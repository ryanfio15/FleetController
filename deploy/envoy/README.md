# `deploy/envoy/` — the mutual-TLS proxy

One file, and it is the entire transport-security boundary for device traffic.
Envoy sits in front of the ingest API, terminates TLS, demands a valid client
certificate, and tells the application who the device is.

**There is exactly one copy of this configuration.** Kubernetes mounts it as a
ConfigMap; Compose bind-mounts the same path. There is no "Kubernetes version"
to drift from the Compose one.

Parent: [`deploy/README.md`](../README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §6.1, §7.1

---

## Contents

| File | What it is |
|---|---|
| `envoy.yaml` | The whole proxy configuration: two listeners, the TLS context, the access log format, and the circuit breakers |

---

## What it does

```
device ──TLS 1.2+, client certificate required──> Envoy :8443
                                                    │
                                        verifies against the project
                                        certificate authority only
                                                    │
                                        adds x-forwarded-client-cert
                                                    │
                                                    v
                                          ingest-api on 127.0.0.1:8080
```

Envoy shares the pod's network namespace with `ingest-api`, which binds
loopback. That means **"the API is reachable only through Envoy" is a property
of the network namespace**, not a NetworkPolicy anyone has to maintain. Nothing
else in the cluster can reach the application, because nothing else is in that
namespace.

---

## The two listeners

### Telemetry, port 8443

The device-facing listener. Published as NodePort 30443.

| Setting | Value | Why |
|---|---|---|
| `require_client_certificate` | `true` | **This is the line that makes an anonymous client fail at the handshake** rather than reach the application |
| `tls_minimum_protocol_version` | TLS 1.2 | Floor |
| `certificate_chain` | `/etc/envoy/tls/tls.crt` | Server certificate |
| `private_key` | `/etc/envoy/tls/tls.key` | Server key |
| `trusted_ca` | `/etc/envoy/tls/ca.crt` | **The project authority, and only the project authority.** A certificate from any other issuer fails here. |

A test asserts the handshake fails — not merely that a non-200 is returned. A
test that only checked for a non-200 would pass against a listener with
`require_client_certificate: false`.

### Observability, port 9100

Metrics only. The ingest API's `/metrics` is on loopback with everything else,
so this listener exposes exactly two paths and nothing more. A separate
ClusterIP Service carries it, so the telemetry NodePort does not accidentally
publish metrics too.

---

## Identity: the header it adds

Envoy is configured with `forward_client_cert_details`, which produces:

```
x-forwarded-client-cert: By=...;Hash=<sha256>;Subject="CN=sim-car-1,O=FleetController";URI=...
```

`ingest-api` parses the Common Name out of this and treats it as the
authoritative vehicle identity.

**A client cannot forge this header.** Envoy overwrites it on every request — a
test asserts that specifically, because a configuration that *appended* instead
of replacing would let a device supply its own identity.

---

## The admin interface is loopback-only

Envoy's admin interface carries `/quitquitquit`, which terminates the process.
It is bound to loopback, and a test asserts that no route reaches the admin
cluster by prefix.

A consequence: **the health probes are TCP probes, not HTTP ones.** There is no
HTTP endpoint the kubelet can reach, and completing a TLS handshake from a probe
would require giving the kubelet a client certificate. Accepting a connection on
8443 is the honest available signal that the listener is up.

That has a cost, covered below.

---

## Protective limits

Each of these is a bound on what one client can consume, and each has a test.

| Limit | Purpose |
|---|---|
| Request timeout | Bounds how long any single request may take |
| Body size cap (1 MiB) | **An oversized body is stopped at the proxy**, before it reaches the application |
| Request header cap | Well below Envoy's own default |
| Per-connection buffer | Pinned to the body cap, so the two agree |
| Cluster circuit breaker | Bounds what can queue into one uvicorn worker |
| Connection cap | Bounds concurrent downstream connections |
| Idle connection reaping | So the connection cap is a concurrency limit, not a capacity limit |
| No retries on the ingest route | A retry would duplicate a write |

Two of these interact in ways worth knowing:

- **The circuit breaker leaves connection slots free for probes.** Otherwise a
  saturated listener would fail its own health checks and be restarted at
  exactly the wrong moment.
- **The connection cap still lets the breaker shed first.** The breaker should
  reject work before the listener refuses connections, because a rejection
  carries a status code and a refused connection does not.
- **The worst-case buffering fits the sidecar's memory limit.** Connection cap ×
  per-connection buffer must not exceed what the container is allowed. A test
  does that arithmetic.

---

## Access logging

Every telemetry request is logged with its certificate, and a rejected handshake
is recorded at the listener — which matters, because a failed handshake never
becomes a request and would otherwise leave no trace at all.

The logged fields include:

| Field | Meaning |
|---|---|
| `cert_fp` | The client certificate's SHA-256 fingerprint |
| `tls_failure` | Why a handshake was rejected: unknown authority, expired certificate, none presented |
| `bytes_received`, `duration_ms` | Size and latency |

**The access logs carry no certificate material** — a fingerprint, never the
certificate itself. A test asserts this. The metrics listener is not logged at
all, since a scrape every 15 seconds would drown the device traffic.

---

## ⚠ The certificate reload problem

> **Envoy reads its certificate files once, at configuration load, and never
> reloads them.**

The files are `filename` data sources. cert-manager renews the server
certificate and rewrites the Secret at day 60; the kubelet updates the projected
files; **Envoy keeps serving the certificate it parsed at startup.** At day 90
every device TLS handshake fails.

And because the probes are TCP probes that succeed at the TCP accept *before*
the handshake, the symptom is:

- a green pod,
- green probes,
- `restartCount: 0`,
- no alert,
- and a fleet that buffers for 30 minutes and then starts dropping readings.

This is the class of failure the project's own notes call the most transferable
lesson: **an expiry that is never an error condition.**

### The fix, in order of preference

1. **Secret discovery service with a `watched_directory`** on the TLS context in
   this file. The only option that needs no restart at all.
2. A reloader controller annotation on the ingest Deployment, with a matching
   annotation on the Certificate. Needs a controller that is not installed.
3. A certificate-expiry alert, which does not fix it but makes day 60 visible
   rather than day 90 catastrophic.

Until then: **the server certificate's renewal needs a pod restart that nothing
currently performs.** The device certificates do not have this problem, because
the simulator re-reads its certificate in place on the client side.

---

## Where the certificates come from

| Environment | Source |
|---|---|
| Kubernetes | cert-manager, from `deploy/k8s/base/certs.yaml`, mounted from the Secret `ingest-server-tls` |
| Compose | `tools/certs/make-ca.sh`, with its output mapped onto the same filenames |

The filenames in this file are cert-manager's (`tls.crt`, `tls.key`, `ca.crt`),
so the Compose path maps `make-ca.sh`'s output onto those names rather than this
file growing a second set of paths.

---

## Validating a change

Envoy can check its own configuration without serving:

```bash
docker run --rm -v "$PWD/deploy/envoy:/etc/envoy:ro" \
  envoyproxy/envoy:v1.32.13 --mode validate -c /etc/envoy/envoy.yaml
```

That catches the mistake that matters most: a listener that **silently serves
plaintext** because the transport socket was misconfigured. A NodePort quietly
serving plaintext would not announce itself.

Then run the unit tests, which parse this file and assert the security
properties:

```bash
python -m pytest tests/unit/test_envoy_config.py -v
```

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| Everything works for 90 days then every handshake fails | Envoy never reloaded the renewed certificate | Restart the ingest deployment; implement secret discovery |
| A green pod with no data arriving | Same cause. TCP probes pass before the handshake | As above |
| A client with a valid certificate is rejected | It was issued by a different authority; only the project authority is trusted | Issue from `fc-ca` |
| An anonymous client gets an HTTP error rather than a handshake failure | `require_client_certificate` is not `true` | Restore it; this is the core assertion |
| A device can set its own identity | The header is being appended rather than overwritten | Envoy must overwrite `x-forwarded-client-cert` |
| `413` from the proxy rather than the application | **Correct** — oversized bodies are stopped at the proxy | Send smaller batches |
| The listener fails its own probes under load | The circuit breaker is not leaving connection slots for probes | Restore the breaker's headroom |
| Duplicate writes after a timeout | A retry policy was added to the ingest route | Remove it; retries duplicate writes |
| A client certificate is stripped and identity fails open | Something is terminating TLS in front of 30443 | Nothing may proxy that port — see [`deploy/k8s/README.md`](../k8s/README.md) |

---

## Related reading

- [`services/ingest-api/README.md`](../../services/ingest-api/README.md) — what sits behind this proxy
- [`deploy/k8s/base/README.md`](../k8s/base/README.md) — the pod, the Secret mount, and `certs.yaml`
- [`tools/certs/README.md`](../../tools/certs/README.md) — the Compose certificate authority
- [`deploy/compose/README.md`](../compose/README.md) — how this is mounted locally
- [`tests/README.md`](../../tests/README.md) — `test_envoy_config.py`
