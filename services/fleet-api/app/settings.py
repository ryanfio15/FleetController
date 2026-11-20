from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """All configuration arrives as environment variables (§4 rule 2).

    The prefix is `FLEET_`, not `FLEET_API_`, and that is deliberate. Every
    other service uses its own name as the prefix, but Kubernetes injects a
    legacy Docker-link variable per Service, and the Service in front of this
    pod is called `fleet-api`:

        FLEET_API_PORT=tcp://10.96.11.4:8081

    A `FLEET_API_` prefix would read that as this service's listen port and
    uvicorn would exit with "Invalid value for '--port'" — the exact failure
    ingest.yaml documents at length. `enableServiceLinks: false` in the
    manifest already prevents it; the shorter prefix means the bug cannot come
    back if someone removes that line.
    """

    model_config = SettingsConfigDict(env_prefix="FLEET_", extra="ignore")

    # Required, deliberately with no default. A default here is a working
    # database credential committed to git (§7.3 — "never commit a key,
    # including a throwaway local one"), and worse, it is a *silent* fallback:
    # a deployment path that forgets FLEET_DB_DSN would connect with it instead
    # of failing. Both existing paths set it (fleet-api.yaml, docker-compose
    # .yml), so this only breaks the paths that were already wrong.
    db_dsn: str
    db_pool_min: int = 1
    # Ten, not four. The detail view fans out five concurrent requests per poll
    # (app.js), so a four-connection pool is saturated by one browser tab and
    # the sixth request queues behind the five in flight.
    db_pool_max: int = 10
    # Seconds to wait for a free connection before giving up. psycopg_pool's
    # default is 30 s, which turns pool exhaustion into a 30-second hang and
    # then an uncaught PoolTimeout; five seconds turns it into a fast 503 the
    # caller can retry (see main.py's _Unavailable).
    db_pool_timeout_s: float = 5.0
    # Server-side cap on a single statement, applied as a libpq connection
    # option so it covers every statement without a per-query round trip. A
    # cancelled query raises QueryCanceled, which is an OperationalError, so it
    # lands on the same 503 path as pool exhaustion rather than a bare 500.
    statement_timeout_ms: int = 5000

    host: str = "0.0.0.0"
    port: int = 8081

    # --- identity -----------------------------------------------------------
    # P3 replaces this with RS256 validation against Keycloak's JWKS (§6.6).
    # Until the realm exists, the caller is whoever the gateway says they are:
    # X-Fleet-User / X-Fleet-Role, defaulted below. The plan explicitly allows
    # this ("Keycloak and the Fleet API can be stubbed (hardcoded dev JWT)"),
    # and it is only tolerable because the cluster is reachable solely through
    # the SSH bastion tunnel — the same gap Grafana's anonymous access accepts.
    #
    # Setting this false makes every request 401, which is what a deployment
    # that has gained real auth should look like if the header path is left in.
    #
    # The default is that safe state, not the convenient one. Both deployment
    # paths opt in explicitly (fleet-api.yaml, docker-compose.yml), so the
    # default costs the demo nothing — and a path that *forgets* the variable (a
    # new overlay, a Helm chart, a bare `docker run`) now gets a hard 401
    # instead of silently getting no authentication at all.
    allow_dev_identity: bool = False
    # Demo-only, and the narrower of the pair above. `allow_dev_identity` says
    # "resolve a caller from headers at all"; this says "and let that caller
    # perform the one write", which is a strictly larger concession and
    # therefore a separate switch.
    #
    # It exists for exactly one reason: the walkthrough in README/`fc.sh` ends
    # with `./fc.sh fault overheat` and then acknowledging the alert in the UI,
    # and the header path sets Caller.verified=False, so without this the
    # Acknowledge button answers 404 under Compose. Compose sets it true;
    # nothing else does.
    #
    # **It must never be true in Kubernetes.** Setting it re-opens precisely the
    # path the verified gate closed: POST /api/v1/alerts/{id}/ack needs no
    # custom header, so a cross-site form POST is a CORS-simple request that
    # commits without a preflight, and alert_id is a BIGSERIAL, so a loop over
    # 1..N from any page an operator visits mass-acknowledges the fleet. An
    # operator who turns this on in a cluster has accepted that, whether or not
    # they know it. The default is False so the only way to get there is to say
    # so explicitly.
    allow_dev_writes: bool = False
    dev_user_id: str = "11111111-1111-1111-1111-111111111111"
    # `owner`, not `admin`: a request carrying no credentials of any kind must
    # land in the *narrow* scope, not on the whole fleet. The role switcher in
    # the UI always sends X-Fleet-Role, so this only ever applies to a caller
    # that asked for nothing — which is exactly the caller that should get the
    # least.
    dev_role: str = "owner"

    # --- query shaping ------------------------------------------------------
    # A vehicle with no reading inside this window is "offline" in the grid.
    # Three sample intervals of slack over the sim's 10 s batch period, so a
    # single late flush does not flip the whole fleet's chips.
    stale_after_seconds: int = 45
    # Caps on what one request may ask the database for. The UI never exceeds
    # them; a hand-written curl can, and a 50-vehicle hypertable scan from an
    # unbounded `since` is the one query here that could hurt.
    max_series_points: int = 2000
    # Six hours, not twenty-four. `?hours=24` over ten metrics aggregates about
    # 864,000 raw rows for one vehicle; at six it is a quarter of that, and the
    # UI never asks for more than one. Raise it again once §5.2's `readings_1m`
    # continuous aggregate exists and long windows can be served from a rollup.
    max_window_hours: int = 6
    max_rows: int = 500


settings = Settings()
