# Build context is the repository root, so the shared library can be copied in.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1
WORKDIR /app

# Layer order is cache order, cheapest-to-invalidate last. The third-party
# install goes first because it is the expensive one and the one that changes
# least; libs/fc_common used to sit above it, so every edit to the shared
# library — touched by design whenever the wire contract moves — invalidated the
# third-party layer in all four images and re-downloaded fastapi/uvicorn/
# psycopg/httpx. That was the dominant cost of `./fc.sh k8s-build` and of CI's
# `images` matrix.
COPY services/fleet-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY libs/fc_common /tmp/fc_common
RUN pip install --no-cache-dir /tmp/fc_common && rm -rf /tmp/fc_common

# The user is created before the application is copied, so editing app/ no
# longer re-runs useradd and a recursive chown. --chown on the COPY is what
# keeps the ownership the old `chown -R` gave it.
RUN useradd --create-home --uid 10001 app && chown -R app /app
COPY --chown=app:app services/fleet-api/app ./app
USER app

EXPOSE 8081
# Unlike ingest-api this binds all interfaces by default: there is no Envoy
# sidecar sharing the namespace, and ingress-nginx reaches it from another pod.
#
# The access log is left ON, unlike ingest-api. `--no-access-log` meant a
# failing request left no trace anywhere: the request counter was incremented
# inside the route bodies, so it covered the success and expected-error paths
# and nothing else, and a 500 appeared in neither the metric nor a log. The
# middleware in main.py fixes the metric; this fixes the other half, and it
# covers the responses no route body produces either (401 from the identity
# dependency, 503 from the pool). The cost is one line per readiness probe,
# which is the right trade for a service whose failures are otherwise silent.
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${FLEET_HOST:-0.0.0.0} --port ${FLEET_PORT:-8081}"]
