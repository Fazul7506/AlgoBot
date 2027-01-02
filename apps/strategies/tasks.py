"""Strategy tasks registered with AlgoBot's PostgreSQL durable job queue."""

from apps.core.job_queue import job_task
from .scheduler import StrategyScheduler
from .services import StrategyService, StrategyPerformanceService


@job_task
def discover_strategies():
    return len(StrategyService().sync_catalog())


@job_task
def execute_strategies(schedule=None):
    return len(StrategyScheduler().tick(schedule))


@job_task
def calculate_strategy_performance(strategy_id):
    from .models import Strategy
    return StrategyPerformanceService().recalculate(Strategy.objects.get(id=strategy_id)).id


@job_task
def optimize_strategy(strategy_id):
    return {"strategy_id": strategy_id, "status": "queued"}
