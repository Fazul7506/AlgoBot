"""Strategy tasks registered with AlgoBot's PostgreSQL durable job queue."""

from apps.core.job_queue import app
from .scheduler import StrategyScheduler
from .services import StrategyService, StrategyPerformanceService


@app.task
def discover_strategies():
    return len(StrategyService().sync_catalog())


@app.task
def execute_strategies(schedule=None):
    return len(StrategyScheduler().tick(schedule))


@app.task
def calculate_strategy_performance(strategy_id):
    from .models import Strategy
    return StrategyPerformanceService().recalculate(Strategy.objects.get(id=strategy_id)).id


@app.task
def optimize_strategy(strategy_id):
    return {"strategy_id": strategy_id, "status": "queued"}
