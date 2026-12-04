from __future__ import annotations

import hashlib
import hmac
import json
import os

from celery import current_app
from django.core.cache import cache
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST


# Deliberately allowlisted: never accept arbitrary task names from a public webhook.
ALLOWED_TASKS = {
    "apps.automation.tasks.process_due_scheduled_tasks": {"limit"},
    "apps.backtesting.tasks.reconcile_backtest_queue": {"limit", "pending_after_seconds", "running_after_seconds"},
    "apps.execution.process_execution_queue": {"batch_size"},
    "apps.ai_engine.tasks.check_ai_data_health": {"timeframe"},
    "apps.ai_engine.tasks.check_model_degradation": set(),
    "apps.ai_engine.tasks.scheduled_ai_training": {"timeframe", "min_accuracy"},
    "apps.ai_engine.tasks.ingest_market_sentiment": set(),
    "apps.ai_engine.tasks.ingest_orderbook_depth": set(),
    "apps.ai_engine.tasks.resolve_prediction_outcomes": {
        "timeframe", "horizon_candles", "batch_size"
    },
    "apps.notifications.tasks.telegram_watchdog": set(),
    "apps.notifications.tasks.recover_stuck_notifications": set(),
}
ALLOWED_SCHEDULES = {
    "automation-due-schedules-every-30-seconds": "apps.automation.tasks.process_due_scheduled_tasks",
    "backtest-queue-recovery-every-minute": "apps.backtesting.tasks.reconcile_backtest_queue",
    "execution-queue-recovery-every-30-seconds": "apps.execution.process_execution_queue",
    "ai-data-health-every-15-minutes": "apps.ai_engine.tasks.check_ai_data_health",
    "ai-model-degradation-every-15-minutes": "apps.ai_engine.tasks.check_model_degradation",
    "ai-training-every-6-hours": "apps.ai_engine.tasks.scheduled_ai_training",
    "ai-training-daily": "apps.ai_engine.tasks.scheduled_ai_training",
    "ai-sentiment-every-15-minutes": "apps.ai_engine.tasks.ingest_market_sentiment",
    "ai-orderbook-every-minute": "apps.ai_engine.tasks.ingest_orderbook_depth",
    "ai-resolve-predictions-every-5-minutes": "apps.ai_engine.tasks.resolve_prediction_outcomes",
    "telegram-watchdog-every-minute": "apps.notifications.tasks.telegram_watchdog",
    "telegram-recover-stuck-every-5-minutes": "apps.notifications.tasks.recover_stuck_notifications",
}
ALLOWED_TIMEFRAMES = {
    "M1", "M2", "M5", "M10", "M15", "M30", "H1", "H4", "D1",
    "1m", "2m", "5m", "10m", "15m", "30m", "1h", "4h", "1d",
}
# Cloudflare Queue messages can be retained for 24 hours. Keep dispatch
# idempotency records for that same window so delayed redeliveries cannot
# enqueue a duplicate after the cache entry expires.
IDEMPOTENCY_TTL_SECONDS = 86_400
MAX_TASK_DISPATCH_BODY_BYTES = 4096


def _active_celery_workers(timeout: float = 1.0) -> dict:
    """Return workers that are alive and consume the exact dispatch queue."""
    try:
        inspector = current_app.control.inspect(timeout=timeout)
        responses = inspector.ping() or {}
        queues = inspector.active_queues() or {}
    except Exception:
        return {}
    if not isinstance(responses, dict) or not isinstance(queues, dict):
        return {}
    ready = {}
    for worker_name, reply in responses.items():
        worker_queues = queues.get(worker_name) or []
        if any(
            isinstance(queue_info, dict) and queue_info.get("name") == "celery"
            for queue_info in worker_queues
        ):
            ready[worker_name] = reply
    return ready


def _validate_kwargs(task_name: str, kwargs: object) -> dict | None:
    if not isinstance(kwargs, dict):
        return None
    allowed = ALLOWED_TASKS[task_name]
    if set(kwargs) - allowed:
        return None
    clean = dict(kwargs)
    if "limit" in clean and (isinstance(clean["limit"], bool) or not isinstance(clean["limit"], int) or not 1 <= clean["limit"] <= 100):
        return None
    if "batch_size" in clean and (
        isinstance(clean["batch_size"], bool) or not isinstance(clean["batch_size"], int) or not 1 <= clean["batch_size"] <= 500
    ):
        return None
    if "horizon_candles" in clean and (
        isinstance(clean["horizon_candles"], bool) or not isinstance(clean["horizon_candles"], int) or not 1 <= clean["horizon_candles"] <= 100
    ):
        return None
    for key, minimum, maximum in (
        ("pending_after_seconds", 60, 86_400),
        ("running_after_seconds", 300, 86_400),
    ):
        if key in clean and (
            isinstance(clean[key], bool) or not isinstance(clean[key], int)
            or not minimum <= clean[key] <= maximum
        ):
            return None
    if "timeframe" in clean and (
        not isinstance(clean["timeframe"], str) or clean["timeframe"] not in ALLOWED_TIMEFRAMES
    ):
        return None
    if "min_accuracy" in clean and (
        not isinstance(clean["min_accuracy"], (int, float))
        or isinstance(clean["min_accuracy"], bool)
        or not 0.0 <= float(clean["min_accuracy"]) <= 1.0
    ):
        return None
    return clean


@csrf_exempt
@require_POST
def cloudflare_task_dispatch(request):
    """Authenticate and enqueue a narrowly allowlisted scheduled Celery task."""
    expected = os.environ.get("CLOUDFLARE_TASK_DISPATCH_TOKEN", "")
    supplied = request.headers.get("Authorization", "")
    if not expected or not hmac.compare_digest(supplied, f"Bearer {expected}"):
        return JsonResponse({"status": "unauthorized"}, status=401)

    if len(request.body) > MAX_TASK_DISPATCH_BODY_BYTES:
        return JsonResponse({"status": "payload_too_large"}, status=413)

    try:
        payload = json.loads(request.body or b"{}")
    except (TypeError, ValueError, UnicodeDecodeError):
        return JsonResponse({"status": "invalid_json"}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "invalid_payload"}, status=400)

    schedule_id = payload.get("schedule_id")
    task_name = payload.get("task")
    scheduled_minute = payload.get("scheduled_minute")
    if (
        not isinstance(schedule_id, str) or not schedule_id or len(schedule_id) > 100
        or not isinstance(task_name, str) or task_name not in ALLOWED_TASKS
        or ALLOWED_SCHEDULES.get(schedule_id) != task_name
        or isinstance(scheduled_minute, bool) or not isinstance(scheduled_minute, int) or scheduled_minute < 0
    ):
        return JsonResponse({"status": "invalid_payload"}, status=400)

    kwargs = _validate_kwargs(task_name, payload.get("kwargs", {}))
    if kwargs is None:
        return JsonResponse({"status": "invalid_kwargs"}, status=400)

    # Celery send_task can publish successfully even when no worker exists.
    # Fail closed so Cloudflare Queue retries instead of acknowledging work that
    # would remain stranded in Redis.
    if not _active_celery_workers(timeout=1.0):
        return JsonResponse({"status": "celery_worker_unavailable"}, status=503)

    # The scheduled slot deduplicates Cloudflare Queue redeliveries. The execution
    # task also retains its own distributed lock; this is not a substitute for it.
    raw_key = f"{schedule_id}:{task_name}:{scheduled_minute}"
    idempotency_key = "cf-task-dispatch:" + hashlib.sha256(raw_key.encode()).hexdigest()
    if not cache.add(idempotency_key, "dispatching", timeout=IDEMPOTENCY_TTL_SECONDS):
        return JsonResponse({"status": "duplicate", "schedule_id": schedule_id}, status=202)

    options = {"queue": "celery"}
    expires = payload.get("expires")
    if expires is not None:
        if isinstance(expires, bool) or not isinstance(expires, int) or not 1 <= expires <= 300:
            cache.delete(idempotency_key)
            return JsonResponse({"status": "invalid_expires"}, status=400)
        options["expires"] = expires

    try:
        result = current_app.send_task(task_name, kwargs=kwargs, **options)
    except Exception:
        # Allow the Queue delivery to retry if publishing to Celery failed.
        cache.delete(idempotency_key)
        return JsonResponse({"status": "dispatch_unavailable"}, status=503)

    cache.set(idempotency_key, result.id or "queued", timeout=IDEMPOTENCY_TTL_SECONDS)
    return JsonResponse(
        {"status": "queued", "schedule_id": schedule_id, "task": task_name, "task_id": result.id},
        status=202,
    )



@require_GET
def cloudflare_task_dispatch_health(request):
    """Confirm the authenticated Celery execution path has a live worker."""
    expected = os.environ.get("CLOUDFLARE_TASK_DISPATCH_TOKEN", "")
    supplied = request.headers.get("Authorization", "")
    if not expected or not hmac.compare_digest(supplied, f"Bearer {expected}"):
        return JsonResponse({"status": "unauthorized"}, status=401)

    responses = _active_celery_workers(timeout=2.0)
    if not responses:
        return JsonResponse({"status": "celery_worker_unavailable"}, status=503)
    return JsonResponse({"status": "ready", "worker_count": len(responses)})
