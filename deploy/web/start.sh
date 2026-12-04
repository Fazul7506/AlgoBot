#!/usr/bin/env bash
# Render owns the HTTP/ASGI process only. Celery, Beat and market streaming
# belong to the separately managed external-worker runtime.
set -Eeuo pipefail

export DJANGO_ENV="${DJANGO_ENV:-production}"
exec daphne --bind 0.0.0.0 --port "${PORT:-10000}" deriv_platform.asgi:application
