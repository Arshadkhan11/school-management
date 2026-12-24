# Multi-stage image for Ednext365 staging/production.
# No secrets are baked in. Runtime config comes from the env file on the server.

FROM python:3.12-slim-bookworm AS builder

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends build-essential libpq-dev \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /build
COPY requirements.txt .
RUN pip install --upgrade pip \
    && pip install --prefix=/install -r requirements.txt

COPY . /build/app
WORKDIR /build/app

# Throwaway key only for collectstatic at build time. Never used at runtime.
ENV DJANGO_SETTINGS_MODULE=karobapaar.settings \
    DJANGO_DEBUG=0 \
    DJANGO_SECRET_KEY=build-only-throwaway-not-for-runtime \
    ALLOWED_HOSTS=localhost \
    BASE_DOMAIN=localhost \
    DATABASE_URL=sqlite://:memory: \
    DJANGO_SECURE_COOKIES=0 \
    CSRF_TRUSTED_ORIGINS=https://localhost \
    KAROBAPAAR_BUILD=1

RUN PYTHONPATH=/install/lib/python3.12/site-packages \
    PATH="/install/bin:$PATH" \
    python manage.py collectstatic --noinput

FROM python:3.12-slim-bookworm AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PATH="/home/appuser/.local/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 curl \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --system --gid 10001 appgroup \
    && useradd --system --uid 10001 --gid appgroup --create-home --home-dir /home/appuser appuser

COPY --from=builder /install /usr/local
COPY --from=builder --chown=appuser:appgroup /build/app /app

# The media volume copies this folder's owner the first time it is created.
RUN install -d -o appuser -g appgroup /app/media

WORKDIR /app
USER appuser

# 2 GB droplet: three workers leave headroom for Postgres + Caddy + OS.
# Threads keep ordinary pages fast while an AI answer is being written.
ENV WEB_CONCURRENCY=3 \
    GUNICORN_THREADS=4 \
    GUNICORN_TIMEOUT=60 \
    PORT=8000

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=40s --retries=3 \
    CMD curl -fsS "http://127.0.0.1:${PORT}/health" || exit 1

CMD gunicorn karobapaar.wsgi:application \
    --bind "0.0.0.0:${PORT}" \
    --workers "${WEB_CONCURRENCY}" \
    --threads "${GUNICORN_THREADS}" \
    --timeout "${GUNICORN_TIMEOUT}" \
    --access-logfile - \
    --error-logfile - \
    --capture-output
