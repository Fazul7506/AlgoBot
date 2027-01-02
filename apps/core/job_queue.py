"""Durable PostgreSQL-backed task queue. No broker or external worker service."""
from __future__ import annotations

import importlib
import json
from datetime import timedelta
from functools import wraps

from django.db import transaction
from django.utils import timezone


class TaskRequest:
    retries = 0
    def __init__(self, task_id=None):
        self.id = task_id


class SynchronousTaskResult:
    def __init__(self, value=None, error=None):
        self.result, self.error = value, error

    def get(self, propagate=True, **_kwargs):
        if self.error is not None and propagate:
            raise self.error
        return self.result


class RegisteredTask:
    def __init__(self, fn, *, bind=False, name=None, **options):
        self.fn, self.bind = fn, bind
        self.name = name or f"{fn.__module__}.{fn.__name__}"
        self.options = options
        wraps(fn)(self)

    def __call__(self, *args, **kwargs):
        if self.bind:
            return self.fn(TaskRequest(), *args, **kwargs)
        return self.fn(*args, **kwargs)

    def run(self, *args, **kwargs):
        return self(*args, **kwargs)

    def delay(self, *args, **kwargs):
        return self.apply_async(args=args, kwargs=kwargs)

    def apply(self, args=None, kwargs=None, throw=False, **_options):
        try:
            return SynchronousTaskResult(self.run(*(args or ()), **(kwargs or {})))
        except Exception as exc:
            if throw:
                raise
            return SynchronousTaskResult(error=exc)

    def apply_async(self, args=None, kwargs=None, countdown=None, eta=None, **options):
        from apps.core.models import DurableJob
        scheduled_at = eta or timezone.now() + timedelta(seconds=max(0, int(countdown or 0)))
        try:
            from django.core.serializers.json import DjangoJSONEncoder
            payload = json.loads(json.dumps({"args": list(args or ()), "kwargs": kwargs or {}}, cls=DjangoJSONEncoder, allow_nan=False))
        except (TypeError, ValueError) as exc:
            raise TypeError(f"Task {self.name} arguments must be JSON serializable") from exc
        with transaction.atomic():
            job = DurableJob.objects.create(
                task_name=self.name, payload=payload, status="pending",
                priority=int(options.get("priority", 5)), scheduled_at=scheduled_at,
                expires_at=(timezone.now() + timedelta(seconds=int(options["expires"]))) if options.get("expires") else None,
            )
        return job


def job_task(*decorator_args, **decorator_kwargs):
    """Register a callable with the PostgreSQL DurableJob runtime."""
    if decorator_args and callable(decorator_args[0]) and len(decorator_args) == 1 and not decorator_kwargs:
        return RegisteredTask(decorator_args[0])

    def decorate(fn):
        return RegisteredTask(fn, **decorator_kwargs)

    return decorate


def load_task(task_name):
    module_name, attr = task_name.rsplit(".", 1)
    module = importlib.import_module(module_name)
    task = getattr(module, attr)
    if not isinstance(task, RegisteredTask):
        raise LookupError(f"Task is not registered: {task_name}")
    return task


PERIODIC_TASKS = (
    ("apps.backtesting.tasks.reconcile_backtest_queue", 60, {"limit": 50, "pending_after_seconds": 300, "running_after_seconds": 3600}),
    ("apps.automation.tasks.process_due_scheduled_tasks", 30, {"limit": 100}),
    ("apps.execution.tasks.process_execution_queue", 30, {"batch_size": 10}),
    ("apps.ai_engine.tasks.migrate_legacy_r2_model_artifacts", 60, {}),
    ("apps.ai_engine.tasks.check_ai_data_health", 900, {"timeframe": "M1"}),
    ("apps.ai_engine.tasks.resolve_prediction_outcomes", 300, {"timeframe": "M1", "horizon_candles": 1, "batch_size": 500}),
    ("apps.ai_engine.tasks.check_model_degradation", 900, {"minimum_samples": 30, "batch_size": 2000}),
    ("apps.ai_engine.tasks.compare_champion_challenger", 21600, {}),
    ("apps.ai_engine.tasks.check_feature_drift", 900, {"minimum_samples": 30, "batch_size": 500}),
    ("apps.notifications.tasks.telegram_watchdog", 60, {}),
    ("apps.notifications.tasks.recover_stuck_notifications", 300, {}),
)


def enqueue_periodic_tasks():
    """Persist periodic work with a DB uniqueness window; no volatile scheduler state."""
    from apps.core.models import DurableJob
    now = timezone.now()
    schedules = PERIODIC_TASKS
    for name, interval, kwargs in schedules:
        # Avoid duplicate pending/running instances and enforce interval from last enqueue.
        latest = DurableJob.objects.filter(task_name=name).order_by("-created_at").first()
        if latest and latest.created_at > now - timedelta(seconds=interval):
            continue
        if DurableJob.objects.filter(task_name=name, status__in=("pending", "running")).exists():
            continue
        try:
            load_task(name).apply_async(kwargs=kwargs, expires=max(interval - 5, 10))
        except Exception:
            import logging
            logging.getLogger(__name__).exception("periodic_job_enqueue_failed task=%s", name)
