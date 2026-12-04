#!/usr/bin/env bash
set -Eeuo pipefail

export DJANGO_ENV="${DJANGO_ENV:-production}"
python manage.py check

CLOUDFLARE_SCHEDULER_ACTIVE="${CLOUDFLARE_SCHEDULER_ACTIVE:-false}"
CLOUDFLARE_MARKET_STREAM_ACTIVE="${CLOUDFLARE_MARKET_STREAM_ACTIVE:-false}"
CLOUDFLARE_SCHEDULER_ACTIVE="${CLOUDFLARE_SCHEDULER_ACTIVE,,}"
CLOUDFLARE_MARKET_STREAM_ACTIVE="${CLOUDFLARE_MARKET_STREAM_ACTIVE,,}"

BEAT_PID=""
WORKER_PID=""
STREAM_PID=""

if [[ "${CLOUDFLARE_SCHEDULER_ACTIVE:-false}" != "true" ]]; then
  celery -A deriv_platform.celery beat --loglevel=INFO --pidfile=/tmp/algobot-celerybeat.pid &
  BEAT_PID=$!
fi

celery -A deriv_platform.celery worker --loglevel=INFO -Q celery --concurrency=2 --prefetch-multiplier=1 --max-tasks-per-child=100 --hostname=general@%h &
WORKER_PID=$!

if [[ "${CLOUDFLARE_MARKET_STREAM_ACTIVE:-false}" != "true" ]]; then
  python manage.py run_market_stream &
  STREAM_PID=$!
fi

cleanup() {
  status=$?
  trap - EXIT INT TERM
  for pid in "$BEAT_PID" "$WORKER_PID" "$STREAM_PID"; do
    if [[ -n "$pid" ]] && kill -0 "$pid" 2>/dev/null; then
      kill -TERM "$pid" 2>/dev/null || true
    fi
  done
  for pid in "$BEAT_PID" "$WORKER_PID" "$STREAM_PID"; do
    if [[ -n "$pid" ]]; then
      wait "$pid" 2>/dev/null || true
    fi
  done
  exit "$status"
}
trap cleanup EXIT INT TERM

# Compose restarts the container if any required child exits. Empty PIDs are
# intentionally skipped when Cloudflare owns Beat or the market stream.
while true; do
  for pid in "$WORKER_PID" "$BEAT_PID" "$STREAM_PID"; do
    if [[ -n "$pid" ]] && ! kill -0 "$pid" 2>/dev/null; then
      echo "External AlgoBot worker child exited (pid=$pid)" >&2
      exit 1
    fi
  done
  sleep 20
done
