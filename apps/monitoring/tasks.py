"""Monitoring tasks registered with AlgoBot's PostgreSQL durable job queue."""

from apps.core.job_queue import app
from .services import (
    AlertEngine,
    HealthMonitoringService,
    LogAggregationService,
    MetricsService,
    MonitoringEngine,
    SelfHealingService,
)


@app.task
def run_health_checks():
    return len(HealthMonitoringService().run_checks())


@app.task
def collect_metrics():
    return MetricsService().collect_application_metrics()


@app.task
def aggregate_logs():
    return LogAggregationService().ingest(
        "system", "INFO", "log aggregation heartbeat", "monitoring"
    ).id


@app.task
def evaluate_alerts(payload=None):
    return len(AlertEngine().evaluate(payload or {}))


@app.task
def run_self_healing(action="restart_monitoring", target="monitoring", payload=None):
    return SelfHealingService().execute(action, target, payload)


@app.task
def analyze_performance():
    return MonitoringEngine().collect()
