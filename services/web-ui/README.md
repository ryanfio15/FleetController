# `services/web-ui/` — the browser interface

Three views over the read API, served as static files by nginx. **No framework
and no build step** — the whole application is one HTML file, one stylesheet and
one JavaScript file, served exactly as they appear in this repository.

Parent: [`services/README.md`](../README.md) · Source:
[`public/`](public/README.md) · Design record:
[`docs/TECHNICAL_PLAN.md`](../../docs/TECHNICAL_PLAN.md) §6.7

---

## Contents

| File | What it is |
|---|---|
| `Dockerfile` | Builds the image: an nginx base plus the three static files |
| `nginx.conf` | The server block. Static serving only — **no proxying.** |
| [`public/`](public/README.md) | The three files that make up the application |

---

## The three views

The application is a hash-routed single page. No server-side routing is
involved, which is why nginx needs no rewrite rules.

| Route | View | What it shows |
|---|---|---|
| `#/fleet` | Fleet grid | One card per vehicle: latest readings, a status chip, and whether it has gone stale |
| `#/vehicle/<id>` | Vehicle detail | Gauges, downsampled time-series charts, that vehicle's trips and alerts, and a Grafana embed |
| `#/alerts` | Alerts inbox | Open alerts newest-first, each with an acknowledge button |

Open **<http://localhost:8088/>** after `./fc.sh up`.

---

## Why no build step

The whole JavaScript file is about 500 lines. It is read once, served as a
single static asset, and is small enough that the absence of a bundler costs
nothing — while a bundler would add a toolchain, a lock file, and a build stage
to every image.

There is also **no content delivery network**. Every asset is served from the
same origin, which is what allows the strict content security policy described
below. Pulling a charting library from a third-party domain would require
loosening it.

---

## This container does not proxy to the API

Worth stating explicitly, because the obvious alternative is wrong here.

A `location /api` block with a `proxy_pass` to `fleet-api` would seem natural.
But the ingress controller **already** routes `/api` to `fleet-api` and `/` to
this pod. A second proxy inside this container would create a **parallel path to
the API** that the NetworkPolicies, the ingress rules, and anything that ever
replaces them know nothing about.

So this container serves files and only files. The browser requests `/api/...`
relative to the page, and the ingress decides where that goes.

### Port 8080, not 80

Nothing here needs a privileged port. Keeping off port 80 means the container
can be squeezed into a non-root security context without the listener having to
change.

---

## Security headers

`nginx.conf` sets these on every response:

| Header | Value | Purpose |
|---|---|---|
| `Content-Security-Policy` | `default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; frame-src 'self'; frame-ancestors 'self'; base-uri 'none'; form-action 'none'` | Everything comes from this origin. No inline scripts, no external anything. |
| `X-Frame-Options` | `SAMEORIGIN` | Refuses to be framed by another site |
| `X-Content-Type-Options` | `nosniff` | Stops the browser guessing content types |
| `Referrer-Policy` | `same-origin` | Does not leak paths to third parties |
| `Cache-Control` | `no-cache` | See below |
| `server_tokens` | `off` | Does not advertise the nginx version in responses and error pages |

### Why `no-cache` and not `no-store`

The browser *may* keep a copy — it just has to revalidate. The image is built
with the `dev` tag, which is reused on every rebuild, so a far-future expiry
would serve yesterday's `app.js` from disk after an upgrade. `no-cache` keeps
caching while guaranteeing freshness.

### `'unsafe-inline'` for styles only

Scripts are strictly same-origin with no inline execution. Styles permit inline
because the charts set a handful of computed dimensions. A test asserts the
policy admits everything the application actually loads, and that the Grafana
proxy path does **not** receive the application's policy — Grafana needs
different rules and inheriting these would break it.

### Two configurations that must agree

There are two nginx configurations in the repository:

| File | Used by |
|---|---|
| `services/web-ui/nginx.conf` | This container |
| [`deploy/compose/web-ui-gateway.conf`](../../deploy/compose/README.md) | The Compose gateway that fronts everything on one origin |

Both must send the same policy and both must refuse to be framed. A test
asserts the two **cannot drift apart**, because a header present in one and
missing from the other would be an inconsistency nobody notices until it
matters.

---

## Two rules the JavaScript keeps

### 1. Nothing enters the page as HTML unless it came from this file

`vehicle_id` equals a certificate Common Name and `label` is operator-supplied,
so **both are escaped**. A fleet dashboard that can be attacked by naming a car
would be a poor advertisement for the project's security chapter.

### 2. The API path is relative

The page is served at `/` and the API at `/api`, through one ingress. An
absolute origin would break the moment the tunnel's local port changed — and the
FABRIC path is reached through an SSH tunnel whose port varies.

---

## The "viewing as" switcher

A dropdown that changes which user the browser claims to be, by setting the
`X-Fleet-User` and `X-Fleet-Role` headers on API requests.

**It is a deliberately obvious stub.** Keycloak is Phase 3; until then anyone
can set those headers. This is a documented gap, acceptable for the same reason
as Grafana's anonymous access: the cluster is reachable only through an SSH
bastion tunnel.

What is **not** stubbed is the rule underneath. Switching to "owner A" and
watching half the fleet disappear is the authorisation rule being demonstrated,
not simulated — the scope is enforced in SQL inside `fleet-api`.

The Grafana link and embed are **hidden from the `owner` role**, and a test
asserts the browser-side gate matches the server's scoped roles exactly. A
browser gate more permissive than the server's would be a disclosure; one less
permissive would be a confusing dead link.

---

## Configuration

This container has no environment variables of its own. Two host ports are
relevant:

| Variable | Default | Effect |
|---|---|---|
| `WEB_UI_PORT` | `8088` | Host port the interface is published on |
| `GRAFANA_PORT` | `3000` | Grafana's own host port, configurable because 3000 is popular |

---

## Running and developing

```bash
./fc.sh up
# open http://localhost:8088/
```

Because there is no build step, editing a file in `public/` and rebuilding is
the whole loop:

```bash
docker compose -f deploy/compose/docker-compose.yml up -d --build web-ui
```

Then hard-reload the browser. `no-cache` means a normal reload should suffice.

---

## Gotchas and failure modes

| Symptom | Cause | Fix |
|---|---|---|
| A blank page with console errors about blocked scripts | Something was added from an external origin; the content security policy forbids it | Serve the asset from this origin |
| Charts render but styles are missing | `style-src` needs `'unsafe-inline'` for computed dimensions | Do not tighten that one without checking the charts |
| Stale JavaScript after a rebuild | A cache header was changed to a far-future expiry | Keep `no-cache`; the `dev` tag is reused |
| `/api` requests 404 | The ingress is not routing `/api` to `fleet-api`. **Do not add a proxy here** | Fix the ingress rule |
| Every API call returns `401` | `FLEET_ALLOW_DEV_IDENTITY=false` | Set it `true` locally |
| Half the fleet disappears | **Correct** — the role switcher is set to an owner | Switch to `admin` |
| Grafana embed is blank | Grafana refuses framing from another origin, or the proxy path inherited the wrong policy | Both are served on one origin for this reason |
| A vehicle name renders as literal HTML | Escaping was removed | Restore `esc`; this is rule 1 |

---

## Related reading

- [`public/README.md`](public/README.md) — the three files in detail
- [`services/fleet-api/README.md`](../fleet-api/README.md) — the only API this talks to
- [`deploy/compose/README.md`](../../deploy/compose/README.md) — the gateway configuration that must stay in step
- [`deploy/k8s/base/README.md`](../../deploy/k8s/base/README.md) — the ingress rules that route `/` and `/api`
- [`tests/README.md`](../../tests/README.md) — `test_fleet_api_hardening.py` covers both nginx configurations
