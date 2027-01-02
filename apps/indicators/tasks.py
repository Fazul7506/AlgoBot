from apps.core.job_queue import job_task

@ app.task
def recalculate_indicators(symbol,timeframe,candles):
    from .services import IndicatorService
    return IndicatorService().calculate_indicators(symbol,timeframe,candles)

@ app.task
def scan_patterns(symbol,timeframe,candles):
    from apps.analysis.patterns import PatternRecognitionService
    return PatternRecognitionService().detect(symbol,timeframe,candles)

@ app.task
def update_trends(symbol,timeframe,candles):
    from apps.analysis.trend import TrendAnalysisService
    return TrendAnalysisService().analyze(symbol,timeframe,candles)

@ app.task
def refresh_indicator_cache():
    return True

@ app.task
def generate_historical_analysis(symbol,timeframe,candles):
    from apps.analysis.services import AnalysisService
    return AnalysisService().analyze(symbol,timeframe,candles)
