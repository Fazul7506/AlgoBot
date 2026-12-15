import asyncio
import json
import logging
import time
from types import SimpleNamespace
from django.utils import timezone
from django.core.serializers.json import DjangoJSONEncoder
from .registry import registry
from .repositories import StrategyRepository, StrategyExecutionRepository, StrategySignalRepository, StrategyPerformanceRepository
from .validator import StrategyValidationService
from apps.core.billing_entitlements import check, check_live_order

log = logging.getLogger(__name__)


class LiveMarketContextService:
    """Fetch broker candles and build a model-compatible live context."""
    def _run(self, awaitable): return asyncio.run(awaitable)
    def _granularity(self, timeframe): return {'M1': 60, 'M5': 300, 'M15': 900, 'M30': 1800, 'H1': 3600, 'H4': 14400, 'D1': 86400}.get(str(timeframe).upper(), 60)
    @staticmethod
    def _rsi(closes, period=14):
        if len(closes) <= period: return 50.0
        gains, losses = [], []
        for a, b in zip(closes[-period - 1:-1], closes[-period:]):
            delta = b - a; gains.append(max(delta, 0)); losses.append(max(-delta, 0))
        avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
        if avg_loss == 0: return 100.0 if avg_gain else 50.0
        return 100.0 - (100.0 / (1.0 + (avg_gain / avg_loss)))
    def build(self, config):
        account = getattr(config, 'broker_account', None)
        if account is None or getattr(account, 'status', None) != 'active': raise RuntimeError('An active broker account is required for autonomous strategy execution')
        from apps.brokers.services import BrokerRegistry
        adapter = BrokerRegistry().adapter(account.broker, account)
        history = self._run(adapter.get_chart_history(config.symbol, mode='candles', count=200, granularity=self._granularity(config.timeframe)))
        items = history.get('items') or []; candles = []
        for item in items:
            try: candles.append({'open': float(item['open']), 'high': float(item['high']), 'low': float(item['low']), 'close': float(item['close']), 'volume': float(item.get('volume', 0) or 0), 'epoch': int(item.get('epoch', 0) or 0)})
            except (KeyError, TypeError, ValueError): continue
        if len(candles) < 25: raise RuntimeError(f'Insufficient live broker candle history for {config.symbol} {config.timeframe}: {len(candles)} usable candles')
        from apps.indicators.basic_features import compute_basic_features
        rows = compute_basic_features(candles); latest, current = rows[-1], candles[-1]; closes = [c['close'] for c in candles]
        trend = 'up' if latest.get('sma5') is not None and latest.get('sma20') is not None and latest['sma5'] > latest['sma20'] else 'down' if latest.get('sma5') is not None and latest.get('sma20') is not None and latest['sma5'] < latest['sma20'] else 'sideways'
        market_data = {'symbol': config.symbol, 'open': current['open'], 'high': current['high'], 'low': current['low'], 'close': current['close'], 'volume': current['volume'], 'epoch': current['epoch'], 'source': 'live_broker'}
        indicator_data = {'sma5': latest.get('sma5'), 'sma20': latest.get('sma20'), 'ema10': latest.get('ema10'), 'ret1': latest.get('ret1', 0.0), 'range': latest.get('range', 0.0), 'rsi': self._rsi(closes), 'trend': trend, 'source': 'live_broker'}
        return market_data, indicator_data, {'source': 'live_broker', 'candles': candles, 'candles_used': len(candles), 'timeframe': config.timeframe, 'latest_epoch': current['epoch']}


class StrategyService:
    def sync_catalog(self): return [StrategyRepository().create_or_update_catalog(cls) for cls in registry.all().values()]

    @staticmethod
    def _historic_candles(symbol, timeframe='M1', start_date=None, end_date=None):
        """Read historical strategy inputs from the canonical persisted Candle store."""
        from apps.market_data.research_data import ResearchDataService
        service = ResearchDataService()
        canonical = service.timeframe(timeframe)
        return service.candles(
            symbol,
            canonical,
            limit=10000,
            start_epoch=int(start_date.timestamp()) if start_date is not None else None,
            end_epoch=int(end_date.timestamp()) if end_date is not None else None,
        )

    @staticmethod
    def run_backtest(strategy_record, symbol, timeframe='M1', start_date=None, end_date=None, min_history=20, mode='candle_close'):
        """Run historical strategy evaluation entirely through canonical app models.

        ``mode`` is an execution-model selector. Candle-close evaluates the
        next candle close; tick mode evaluates each next historical tick while
        remaining strictly inside the requested historical boundary.
        """
        mode = str(mode or 'candle_close').strip().lower()
        if mode not in {'candle_close', 'tick'}:
            raise ValueError('Unsupported backtest execution mode')
        if start_date is not None and end_date is not None and end_date <= start_date:
            raise ValueError('end_date must be later than start_date')
        if mode == 'tick':
            from apps.market_data.models import Tick
            tick_qs = Tick.objects.filter(symbol__symbol=symbol).order_by('epoch', 'id')
            if start_date is not None: tick_qs = tick_qs.filter(epoch__gte=int(start_date.timestamp()))
            if end_date is not None: tick_qs = tick_qs.filter(epoch__lte=int(end_date.timestamp()))
            ticks = list(tick_qs.values('quote', 'volume', 'epoch'))
            if len(ticks) <= min_history: raise ValueError('Insufficient canonical tick history for the selected symbol and exact date range')
            rows = None
        else:
            candles = StrategyService._historic_candles(symbol, timeframe, start_date, end_date)
            if len(candles) <= min_history: raise ValueError('Insufficient canonical candle history for the selected symbol, timeframe and date range')
            from apps.indicators.basic_features import compute_basic_features
            rows = compute_basic_features(candles)
        strategy_cls = registry.get(getattr(strategy_record, 'slug', '') or str(getattr(strategy_record, 'name', '')).lower().replace(' ', '_'))
        if strategy_cls is None:
            raise ValueError('Selected strategy is not registered in the canonical strategy registry')
        config = SimpleNamespace(criteria={}, parameters={})
        trades = []
        equity = [1000.0]
        if mode == 'tick':
            for index in range(min_history, len(ticks) - 1):
                current, nxt = ticks[index], ticks[index + 1]
                quote, next_quote = float(current['quote']), float(nxt['quote'])
                history = [float(t['quote']) for t in ticks[:index + 1]]
                trend = 'up' if quote > history[max(0, len(history)-20)] else 'down' if quote < history[max(0, len(history)-20)] else 'sideways'
                market_data = {'symbol': symbol, 'open': quote, 'high': quote, 'low': quote, 'close': quote, 'volume': float(current['volume'] or 0), 'epoch': int(current['epoch'])}
                indicator_data = {'sma5': sum(history[-5:]) / min(5, len(history)), 'sma20': sum(history[-20:]) / min(20, len(history)), 'ret1': (quote / history[-2] - 1) if len(history) > 1 and history[-2] else 0.0, 'range': 0.0, 'rsi': LiveMarketContextService._rsi(history), 'trend': trend, 'source': 'historical_tick'}
                strategy = strategy_cls(configuration=config, market_data=market_data, indicator_data=indicator_data); strategy.initialize(); result = strategy.execute(); signal = str(result.get('signal') or '').upper()
                if signal not in {'BUY', 'SELL'}: continue
                profit = 1.0 if (signal == 'BUY' and next_quote > quote) or (signal == 'SELL' and next_quote < quote) else -1.0
                trades.append({'index': index + 1, 'signal': signal, 'mode': mode, 'entry_price': quote, 'exit_price': next_quote, 'profit': profit, 'entry_epoch': int(current['epoch']), 'exit_epoch': int(nxt['epoch'])})
                equity.append(equity[-1] + profit)
        else:
            for index in range(min_history, len(candles) - 1):
                current = candles[index]; indicators = rows[index]
                market_data = {'symbol': symbol, 'open': float(current['open']), 'high': float(current['high']), 'low': float(current['low']), 'close': float(current['close']), 'volume': float(current['volume'] or 0), 'epoch': int(current['epoch'])}
                closes = [float(c['close']) for c in candles[:index + 1]]
                trend = 'up' if indicators.get('sma5') is not None and indicators.get('sma20') is not None and indicators['sma5'] > indicators['sma20'] else 'down' if indicators.get('sma5') is not None and indicators.get('sma20') is not None and indicators['sma5'] < indicators['sma20'] else 'sideways'
                indicator_data = {**indicators, 'trend': trend, 'rsi': LiveMarketContextService._rsi(closes)}
                strategy = strategy_cls(configuration=config, market_data=market_data, indicator_data=indicator_data)
                strategy.initialize(); result = strategy.execute(); signal = str(result.get('signal') or '').upper()
                if signal not in {'BUY', 'SELL'}: continue
                next_candle = candles[index + 1]
                entry = float(current['close'])
                exit_price = float(next_candle['close'])
                profit = 1.0 if (signal == 'BUY' and exit_price > entry) or (signal == 'SELL' and exit_price < entry) else -1.0
                trades.append({'index': index + 1, 'signal': signal, 'mode': mode, 'entry_price': entry, 'exit_price': exit_price, 'profit': profit, 'entry_epoch': int(current['epoch']), 'exit_epoch': int(next_candle['epoch'])})
                equity.append(equity[-1] + profit)
        profits = [trade['profit'] for trade in trades]; wins = sum(p > 0 for p in profits); losses = sum(p < 0 for p in profits); total_profit = float(sum(profits)); gross_profit = sum(p for p in profits if p > 0); gross_loss = abs(sum(p for p in profits if p < 0)); drawdown = max((max(equity[:i + 1]) - equity[i]) for i in range(len(equity))) if equity else 0
        return {'mode': mode, 'total_trades': len(profits), 'wins': wins, 'losses': losses, 'win_rate': (wins / len(profits) * 100) if profits else 0, 'expectancy': (sum(profits) / len(profits)) if profits else 0, 'sharpe_ratio': 0, 'sortino_ratio': 0, 'max_drawdown': drawdown, 'profit_factor': (gross_profit / gross_loss) if gross_loss else (float('inf') if gross_profit else 0), 'total_profit': total_profit, 'roi': total_profit / 1000 * 100, 'equity_curve': equity, 'trades': trades}


class StrategyExecutionService:
    @staticmethod
    def _strategy_client_request_id(config, signal, market_data):
        """Stable per-configuration/per-market-event idempotency key."""
        source = market_data if isinstance(market_data, dict) else {}
        epoch = source.get("epoch")
        try:
            epoch = int(epoch)
        except (TypeError, ValueError, OverflowError):
            return ""
        if epoch <= 0 or not getattr(config, "pk", None):
            return ""
        return f"strategy-{config.pk}-{epoch}-{str(signal).lower()}"[:80]

    def _auto_execute_if_allowed(self, config, result, market_data=None):
        """Execute only a strategy-produced trade signal; never a manual terminal order."""
        if not (config.enabled and config.is_active and config.strategy.enabled): return None
        if (result.get('criteria') or {}).get('passed', True) is not True: return None
        signal = str(result.get('signal') or '').upper()
        if signal not in {'BUY', 'SELL'}: return None
        account = getattr(config, 'broker_account', None)
        if account is None: return None
        parameters = config.parameters or {}; stake = parameters.get('stake')
        if stake in (None, '', 0, '0', 0.0): return {'status': 'skipped', 'reason': 'strategy_stake_not_configured'}
        allowed, used, limit = check(config.user, 'orders')
        if not allowed: return {'status': 'blocked', 'reason': 'ORDER_LIMIT_REACHED', 'used': used, 'limit': limit}
        environment = str(getattr(account, 'account_type', '') or '').lower().strip()
        if environment == 'real':
            if not bool(getattr(account.broker, 'is_live_trading_supported', False)):
                return {'status': 'blocked', 'reason': 'BROKER_NOT_LIVE_CAPABLE'}
            allowed_live, used_live, limit_live = check_live_order(config.user)
            if not allowed_live: return {'status': 'blocked', 'reason': 'LIVE_ORDER_LIMIT_REACHED', 'used': used_live, 'limit': limit_live}
            if not bool(getattr(__import__('django.conf', fromlist=['settings']).settings, 'ALLOW_LIVE_TRADING', False)): return {'status': 'blocked', 'reason': 'LIVE_TRADING_DISABLED'}
        client_request_id = self._strategy_client_request_id(config, signal, market_data)
        if not client_request_id:
            return {'status': 'blocked', 'reason': 'STRATEGY_MARKET_EVENT_IDEMPOTENCY_KEY_UNAVAILABLE'}
        try:
            from apps.execution.engine import ExecutionEngine
            order = ExecutionEngine().place_consensus_order(config.user, symbol=config.symbol, timeframe=config.timeframe, context=None, risk_context=(parameters.get('risk') or {}), broker_account=account, direction=signal.lower(), order_type=str(parameters.get('order_type') or 'market'), contract_type=str(parameters.get('contract_type') or ''), stake=stake, strategy=config.strategy.slug, client_request_id=client_request_id, validation_context={'trigger': 'strategy_scheduler', 'execution_mode': 'strategy_auto', 'strategy_configuration_id': config.id, 'criteria': result.get('criteria') or {}})
            return {'status': 'queued', 'order_id': order.id, 'execution_mode': 'strategy_auto'}
        except Exception as exc:
            log.exception('Strategy autonomous order was blocked', extra={'strategy': config.strategy.slug, 'configuration_id': config.id}); return {'status': 'blocked', 'reason': str(exc)}

    def run_configuration(self, config, market_data=None, indicator_data=None):
        start = time.perf_counter(); execution = StrategyExecutionRepository().create(strategy=config.strategy, configuration=config, symbol=config.symbol, timeframe=config.timeframe, status='running')
        try:
            if market_data is None or indicator_data is None: market_data, indicator_data, handoff = LiveMarketContextService().build(config)
            else: handoff = {'source': 'caller_supplied', 'timeframe': config.timeframe}
            if not market_data or market_data.get('close') is None: raise RuntimeError('No live market price was supplied to strategy execution')
            cls = registry.get(config.strategy.slug); strat = cls(config, market_data, indicator_data); strat.initialize(); strat.validate(); result = strat.execute();
            if result.get('signal') is not None:
                StrategyValidationService().validate_signal(result['signal'])
            criteria_passed = (result.get('criteria') or {}).get('passed', True); ai_enabled = (config.parameters or {}).get('ai_ensemble_enabled', True); ai_consensus = None; ai_error = None
            if ai_enabled and criteria_passed:
                try:
                    from apps.ai_engine.services import PredictionService, RecommendationService
                    ai_context = {'market_data': market_data, 'indicators': indicator_data, 'strategy': {'confidence': result.get('confidence')}, 'risk': (config.parameters or {}).get('risk', {}), 'candles': handoff.get('candles', [])}
                    strategy_signal = result.get('signal')
                    strategy_confidence = result.get('confidence')
                    prediction = PredictionService().predict(config.symbol, config.timeframe, ai_context, user=config.user)
                    recommendation = RecommendationService().recommend(config.symbol, prediction, user=config.user)
                    ai_consensus = (prediction.payload or {}).get('consensus') or {}
                    result = {**result, 'strategy_signal': strategy_signal, 'strategy_confidence': strategy_confidence,
                              'ai_recommendation': recommendation.recommendation if recommendation.recommendation in {'BUY', 'SELL'} else None,
                              'ai_confidence': recommendation.confidence, 'ai_consensus': ai_consensus,
                              'ai_prediction_id': prediction.pk, 'ai_recommendation_id': recommendation.pk,
                              'market_data_handoff': {k: v for k, v in handoff.items() if k != 'candles'}}
                except Exception as exc:
                    ai_error = f'{exc.__class__.__name__}: {exc}'; log.warning('AI enhancement unavailable; preserving strategy result', extra={'strategy': config.strategy.slug, 'error': ai_error})
            result['ai_enabled'] = ai_enabled; result['ai_consensus'] = ai_consensus
            if ai_error: result['ai_error'] = ai_error
            if not criteria_passed: result['signal'] = None; result['confidence'] = None; result['ai_blocked_by_criteria'] = True
            auto_execution = self._auto_execute_if_allowed(config, result, market_data)
            if auto_execution: result['auto_execution'] = auto_execution
            safe_result = json.loads(json.dumps(result, cls=DjangoJSONEncoder))
            execution.signal = result.get('signal'); execution.confidence = result.get('confidence'); execution.status = 'completed'; execution.completed_at = timezone.now(); execution.latency_ms = (time.perf_counter() - start) * 1000; execution.context = safe_result; execution.save()
            if result.get('signal') in {'BUY', 'SELL'} and result.get('confidence') is not None:
                StrategySignalRepository().create(strategy=config.strategy, configuration=config, symbol=config.symbol, signal=result['signal'], confidence=result.get('confidence'), entry_price=result.get('entry_price'), stop_loss=result.get('stop_loss'), take_profit=result.get('take_profit'), metadata=safe_result)
            return execution
        except Exception as exc:
            execution.status = 'failed'; execution.error = str(exc); execution.completed_at = timezone.now(); execution.latency_ms = (time.perf_counter() - start) * 1000; execution.save(); log.exception('Strategy execution failed'); return execution


class StrategyPerformanceService:
    def recalculate(self, strategy):
        perf = StrategyPerformanceRepository().for_strategy(strategy); qs = strategy.executions.filter(status='completed').exclude(signal='HOLD'); perf.total_trades = qs.count(); perf.wins = strategy.executions.filter(context__outcome='win').count(); perf.losses = strategy.executions.filter(context__outcome='loss').count(); perf.win_rate = (perf.wins / perf.total_trades * 100) if perf.total_trades else 0; perf.last_updated = timezone.now(); perf.save(); return perf
