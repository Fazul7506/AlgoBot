"""Monitoring tasks registered with AlgoBot's PostgreSQL durable job queue."""

from apps.core.job_queue import job_task
from .services import (
    AlertEngine,
    HealthMonitoringService,
    LogAggregationService,
    MetricsService,
    MonitoringEngine,
    SelfHealingService,
)


@job_task
def run_health_checks():
    return len(HealthMonitoringService().run_checks())


@job_task
def collect_metrics():
    return MetricsService().collect_application_metrics()


@job_task
def aggregate_logs():
    return LogAggregationService().ingest(
        "system", "INFO", "log aggregation heartbeat", "monitoring"
    ).id


@job_task
def evaluate_alerts(payload=None):
    return len(AlertEngine().evaluate(payload or {}))


@job_task
def run_self_healing(action="restart_monitoring", target="monitoring", payload=None):
    return SelfHealingService().execute(action, target, payload)


@job_task
def analyze_performance():
    return MonitoringEngine().collect()
