import os


from celery import Celery
from celery.signals import task_postrun, task_prerun
from django.db import close_old_connections
from celery.schedules import crontab

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deriv_platform.settings")

app = Celery("deriv_platform")
app.config_from_object("django.conf:settings", namespace="CELERY")
app.autodiscover_tasks()


@task_prerun.connect

def _close_stale_task_connections(*args, **kwargs):
    """Release stale Django DB connections before a long-running task."""
    close_old_connections()


@task_postrun.connect

def _close_task_connections(*args, **kwargs):
    """Release obsolete/failed DB connections after every Celery task."""
    close_old_connections()


app.conf.beat_schedule = {
    "backtest-queue-recovery-every-minute": {
        "task": "apps.backtesting.tasks.reconcile_backtest_queue",
        "schedule": 60.0,
        "kwargs": {"limit": 50, "pending_after_seconds": 300, "running_after_seconds": 3600},
        "options": {"queue": "celery", "expires": 55},
    },
    "automation-due-schedules-every-30-seconds": {
        "task": "apps.automation.tasks.process_due_scheduled_tasks",
        "schedule": 30.0,
        "kwargs": {"limit": 100},
        "options": {"queue": "celery", "expires": 25},
    },
    "execution-queue-recovery-every-30-seconds": {
        "task": "apps.execution.process_execution_queue",
        "schedule": 30.0,
        "kwargs": {"batch_size": 10},
        # Do not let a slow execution cycle create an unbounded backlog of
        # database-heavy polling tasks. A fresh tick replaces an expired one.
        # The task also takes a distributed Redis lock, so execution remains
        # logically singleton even though the general worker handles other jobs.
        "options": {"queue": "celery", "expires": 25},
    },
    "ai-data-health-every-15-minutes": {
        "task": "apps.ai_engine.tasks.check_ai_data_health",
        "schedule": crontab(minute="*/15"),
        "kwargs": {"timeframe": "M1"},
    },
    "ai-resolve-predictions-every-5-minutes": {
        "task": "apps.ai_engine.tasks.resolve_prediction_outcomes",
        "schedule": crontab(minute="*/5"),
        "kwargs": {"timeframe": "M1", "horizon_candles": 1, "batch_size": 500},
    },
    "ai-model-drift-measurement-every-15-minutes": {
        "task": "apps.ai_engine.tasks.check_model_degradation",
        "schedule": crontab(minute="*/15"),
        "kwargs": {"minimum_samples": 30, "batch_size": 2000},
        "options": {"queue": "celery", "expires": 840},
    },
    "ai-champion-challenger-shadow-comparison-every-6-hours": {
        "task": "apps.ai_engine.tasks.compare_champion_challenger",
        "schedule": crontab(minute=17, hour="*/6"),
        "options": {"queue": "celery", "expires": 21000},
    },
    "ai-feature-population-drift-every-15-minutes": {
        "task": "apps.ai_engine.tasks.check_feature_drift",
        "schedule": crontab(minute="7,22,37,52"),
        "kwargs": {"minimum_samples": 30, "batch_size": 500},
        "options": {"queue": "celery", "expires": 840},
    },
    "telegram-watchdog-every-minute": {
        "task": "apps.notifications.tasks.telegram_watchdog",
        "schedule": crontab(),
    },
    "telegram-recover-stuck-every-5-minutes": {
        "task": "apps.notifications.tasks.recover_stuck_notifications",
        "schedule": crontab(minute="*/5"),
    },
}
