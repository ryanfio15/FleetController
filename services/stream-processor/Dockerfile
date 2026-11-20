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
COPY services/stream-processor/requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY libs/fc_common /tmp/fc_common
RUN pip install --no-cache-dir /tmp/fc_common && rm -rf /tmp/fc_common

# The user is created before the application is copied, so editing app/ no
# longer re-runs useradd and a recursive chown. --chown on the COPY is what
# keeps the ownership the old `chown -R` gave it.
RUN useradd --create-home --uid 10001 app && chown -R app /app
COPY --chown=app:app services/stream-processor/app ./app
USER app

EXPOSE 9100
CMD ["python", "-m", "app.main"]
