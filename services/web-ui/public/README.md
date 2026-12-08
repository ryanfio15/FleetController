# `services/web-ui/public/` — the static application

Three files. Together they are the entire browser interface: no framework, no
bundler, no external dependencies. What is in this directory is exactly what the
browser receives.

Parent: [`services/web-ui/README.md`](../README.md)

| File | Lines | What it is |
|---|---|---|
| `index.html` | 74 | The page shell: the three view containers and the navigation |
| `app.js` | 515 | The whole application — routing, fetching, rendering, charts |
| `styles.css` | 317 | All styling, including the status colours and the chart layout |

---

## `index.html` — the shell

A small document holding the navigation, the "viewing as" switcher, and an empty
container per view. Everything else is rendered by `app.js`.

It loads **no external resources** — no font service, no charting library from a
content delivery network, no analytics. That is what makes the strict content
security policy possible. Adding a single external script would require
loosening `script-src`, which is the one header protecting a dashboard that
displays operator-supplied text.

---

## `app.js` — the application

### Routing

Hash-based, so no server-side routing is needed:

| Hash | View |
|---|---|
| `#/fleet` | Status grid, one card per vehicle |
| `#/vehicle/<id>` | Gauges, downsampled charts, trips, alerts, Grafana embed |
| `#/alerts` | Inbox with acknowledge |

### The two rules it keeps

These are stated at the top of the source and are worth repeating because both
are easy to break with an innocuous-looking change.

**1. Nothing goes into the page as HTML unless it came from this file.**

`vehicle_id` equals a certificate Common Name, and `label` is operator-supplied.
Both pass through an escaping helper (`esc`) before rendering. A fleet dashboard
that can be attacked by naming a car would undermine the whole security chapter
of the project.

If you add a field to a card, escape it. The content security policy is a second
line of defence, not a substitute.

**2. The API path is relative.**

The page is served at `/` and the API at `/api`, through one ingress. An
absolute origin would break the moment the tunnel's local port changed — and the
FABRIC deployment is reached through an SSH tunnel whose local port varies by
session.

### What it fetches

| View | Endpoints |
|---|---|
| Fleet grid | `GET /api/v1/summary`, `GET /api/v1/vehicles` |
| Vehicle detail | `GET /api/v1/vehicles/{id}`, `.../series`, `.../trips` |
| Alerts | `GET /api/v1/alerts`, `POST /api/v1/alerts/{id}/ack` |

Every request carries the `X-Fleet-User` and `X-Fleet-Role` headers set by the
switcher.

### Charts

Drawn directly, with no library. The series endpoint already downsamples and
caps the number of points — the API ceils the bucket width and clamps the window
— so the browser receives data sized for the display rather than thinning it
itself.

### The role switcher

Changes the two identity headers. The Grafana link and embed are **hidden from
the `owner` role**, and a test asserts this browser-side gate matches the
server's scoped roles exactly. More permissive than the server would be a
disclosure; less permissive would be a confusing dead link.

This is a **stub for Keycloak**, which is Phase 3. Anyone can set these headers.
The authorisation rule it demonstrates, though, is real and enforced in SQL
inside `fleet-api` — which is why switching to an owner genuinely removes
vehicles from the response rather than hiding them in the browser.

---

## `styles.css` — styling

All of it, including:

- The status colours — healthy, warning, critical, stale — which should stay
  distinguishable without relying on colour alone.
- The grid layout for the fleet view.
- The chart container sizing. The charts set a few computed dimensions inline,
  which is why the content security policy permits `'unsafe-inline'` for styles
  but **not** for scripts.

---

## Developing

No build step. Edit, rebuild the container, reload:

```bash
docker compose -f deploy/compose/docker-compose.yml up -d --build web-ui
# then reload http://localhost:8088/
```

`Cache-Control: no-cache` means the browser revalidates, so a normal reload is
enough. If you see stale code, check that nobody changed the cache header to a
far-future expiry — the image uses the `dev` tag on every rebuild, so a long
expiry serves yesterday's file.

---

## Changing these files

1. **Escape anything that came from the API.** Rule 1 above.
2. **Keep API paths relative.** Rule 2 above.
3. **Do not add an external resource.** It requires loosening the content
   security policy, which protects the page from the operator-supplied text it
   displays.
4. If you change the role gate, run
   `python -m pytest tests/unit/test_fleet_api_hardening.py -v` — the test
   compares the browser gate against the server's scoped roles.
5. Follow [`CLAUDE.md`](../../../CLAUDE.md) rule 1: the comments in these files
   are written for agents, so record the failure mode you are preventing.

---

## Gotchas

| Symptom | Cause | Fix |
|---|---|---|
| A vehicle name renders as literal markup | Escaping was removed from that field | Restore `esc` |
| Console reports a blocked script | An external origin was added | Serve it from this origin instead |
| Styles vanish after tightening the policy | Charts need inline styles | Keep `'unsafe-inline'` for `style-src` only |
| `/api` requests 404 | The ingress is not routing `/api`. **Do not add a proxy to nginx** | Fix the ingress |
| The interface breaks when the tunnel port changes | An absolute API origin crept in | Keep paths relative |
| Charts look coarse | The API caps points at 2,000 and ceils the bucket | Raise `FLEET_MAX_SERIES_POINTS` |

---

## Related reading

- [`services/web-ui/README.md`](../README.md) — the server, headers and policy
- [`services/fleet-api/README.md`](../../fleet-api/README.md) — every endpoint consumed here
- [`deploy/grafana/README.md`](../../../deploy/grafana/README.md) — the embedded dashboards
