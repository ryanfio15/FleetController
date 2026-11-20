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
COPY services/ingest-api/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY libs/fc_common /tmp/fc_common
RUN pip install --no-cache-dir /tmp/fc_common && rm -rf /tmp/fc_common

# The user is created before the application is copied, so editing app/ no
# longer re-runs useradd and a recursive chown. --chown on the COPY is what
# keeps the ownership the old `chown -R` gave it.
RUN useradd --create-home --uid 10001 app && chown -R app /app
COPY --chown=app:app services/ingest-api/app ./app
USER app

EXPOSE 8080
# --limit-concurrency bounds in-flight requests so a NATS slowdown cannot pile
# up unbounded bodies, each holding its own copy, against a 256Mi limit. At the
# 1 MiB body cap the worst case is ~32 MiB of bodies (~96 MiB counting
# Starlette's chunk list and the parsed document) which fits with room to
# spare; real batches are ~36 KB and steady-state concurrency is ~1, so this
# only ever bites under abuse. Over the limit uvicorn answers 503, which is the
# response the device already knows how to retry. Note the flag gates **open
# connections**, not in-flight requests, and the Envoy circuit breaker in
# deploy/envoy/envoy.yaml is sized against this number — the invariant is
# written out there.
#
# --no-access-log is kept and now actually holds: fc_common.logging.setup()
# used to clear this logger's handlers and re-enable propagation, which put the
# access line back via the root JSON handler and made the flag decorative. It
# is off deliberately, because that line carries neither vehicle_id nor
# batch_id and its peer is always 127.0.0.1 (the sidecar is the client), so it
# duplicated ~12.5 lines/s/pod of strictly less information than the Envoy HCM
# access log — against a container-log retention budget of a few hours. The
# attributable record is Envoy's line plus the "batch accepted" line in
# app/main.py.
CMD ["sh", "-c", "exec uvicorn app.main:app --host ${INGEST_HOST:-127.0.0.1} --port ${INGEST_PORT:-8080} --limit-concurrency ${INGEST_LIMIT_CONCURRENCY:-32} --no-access-log"]
