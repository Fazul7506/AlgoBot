import logging
import asyncio

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework import viewsets, permissions, decorators, response, status
from rest_framework.decorators import permission_classes
from apps.core.permissions import BrokerOnboardingRequired
from rest_framework.exceptions import ValidationError
from .models import Backtest, BacktestClusterJob, BacktestStatistics
from .serializers import BacktestSerializer, BacktestStatisticsSerializer, BacktestTradeSerializer, canonical_timeframe
from apps.strategies.models import Strategy as StrategyModel
from apps.market_data.models import Tick
from apps.market_data.services import MarketDataService
from apps.market_data.constants import TIMEFRAMES
from apps.market_data.broker_native import BACKTEST_TIMEFRAMES
from apps.market_data.research_data import ResearchDataService
from apps.market_data.historical import persist_broker_chart_history, persist_broker_tick_history
from apps.brokers.services import BrokerRegistry
from apps.core.account_context import get_active_account
from apps.core.billing_entitlements import check, effective_plan

log = logging.getLogger(__name__)


class BacktestViewSet(viewsets.ModelViewSet):
    serializer_class = BacktestSerializer
    permission_classes = [permissions.IsAuthenticated, BrokerOnboardingRequired]

    def get_queryset(self):
        return Backtest.objects.filter(user=self.request.user)

    def _queue(self, backtest):
        """Create a durable queue record and publish without holding a DB lock.

        Publishing a Celery message inside the create/update transaction can
        block the HTTP request on a dead Redis connection. It also lets a fast
        worker observe an uncommitted Backtest row. Persist first, then publish.
        """
        from .tasks import execute_backtest

        BacktestClusterJob.objects.update_or_create(
            backtest=backtest,
            defaults={
                'priority': 5,
                'worker_id': '',
                'attempts': 0,
                'status': 'pending',
                'scheduled_at': timezone.now(),
                'locked_at': None,
            },
        )

        if not getattr(settings, 'USE_CELERY', True) or not hasattr(execute_backtest, 'apply_async'):
            detail = 'Backtest worker is not configured. Start the Celery worker before running historical tests.'
            backtest.status = 'failed'
            backtest.result_snapshot = {
                'status': 'failed',
                'code': 'BACKTEST_WORKER_UNAVAILABLE',
                'error': detail,
                'start_date': backtest.start_date.isoformat(),
                'end_date': backtest.end_date.isoformat(),
            }
            backtest.save(update_fields=['status', 'result_snapshot', 'updated_at'])
            BacktestClusterJob.objects.filter(backtest=backtest).update(status='failed', locked_at=None)
            return False

        backtest.status = 'pending'
        backtest.save(update_fields=['status', 'updated_at'])
        try:
            execute_backtest.apply_async(args=(backtest.pk,), retry=False)
            return True
        except Exception as exc:
            detail = f'{exc.__class__.__name__}: {exc}'
            log.exception('Unable to publish backtest job', extra={'backtest_id': backtest.pk})
            backtest.status = 'failed'
            backtest.result_snapshot = {
                'status': 'failed',
                'code': 'BACKTEST_QUEUE_UNAVAILABLE',
                'error': detail,
                'start_date': backtest.start_date.isoformat(),
                'end_date': backtest.end_date.isoformat(),
            }
            backtest.save(update_fields=['status', 'result_snapshot', 'updated_at'])
            BacktestClusterJob.objects.filter(backtest=backtest).update(status='failed', locked_at=None)
            return False

    def perform_create(self, serializer):
        allowed, used, limit = check(self.request.user, 'backtests')
        if not allowed:
            plan = effective_plan(self.request.user)
            raise ValidationError({'detail': f'Your {plan.name} backtest allowance has been reached for today.', 'code': 'BACKTEST_LIMIT_REACHED', 'plan': plan.key, 'used': used, 'limit': limit})

        data = self.request.data
        start_date = parse_datetime(str(data.get('start_date') or ''))
        end_date = parse_datetime(str(data.get('end_date') or ''))
        if not start_date or not end_date:
            raise ValidationError({'date_range': 'Valid start_date and end_date are required.'})
        if timezone.is_naive(start_date):
            start_date = timezone.make_aware(start_date)
        if timezone.is_naive(end_date):
            end_date = timezone.make_aware(end_date)
        if end_date <= start_date:
            raise ValidationError({'date_range': 'End date/time must be later than start date/time.'})
        if end_date > timezone.now():
            raise ValidationError({'end_date': 'Backtests are historical only; end date/time cannot be in the future.'})

        symbol = str(data.get('symbol') or '').strip().upper()
        timeframe = canonical_timeframe(data.get('timeframe'))
        strategy_id = data.get('strategy_id')
        strategy_ref = str(data.get('strategy') or data.get('strategy_slug') or '').strip()
        if not symbol or not timeframe or not (strategy_id or strategy_ref):
            raise ValidationError({'detail': 'strategy, symbol, timeframe, start_date and end_date are required.'})
        market = MarketDataService.symbols.catalogue(
            active=True, tradable=True, symbol=symbol
        ).first()
        if not market:
            raise ValidationError({'symbol': 'The selected instrument is not in the active broker market catalogue.'})
        supported_timeframes = BACKTEST_TIMEFRAMES if str(market.broker or "").strip().lower() == "deriv" else tuple(TIMEFRAMES.keys())
        if timeframe not in supported_timeframes:
            raise ValidationError({
                'timeframe': (
                    f"The selected timeframe '{timeframe}' is not supported by the connected {market.broker} broker "
                    f"for this instrument. Choose one of: {', '.join(supported_timeframes)}."
                )
            })

        strategy = None
        if strategy_id:
            try:
                strategy = StrategyModel.objects.filter(pk=int(strategy_id), enabled=True).first()
            except (TypeError, ValueError):
                strategy = None
        if strategy is None and strategy_ref:
            strategy = StrategyModel.objects.filter(slug__iexact=strategy_ref, enabled=True).first() or StrategyModel.objects.filter(name__iexact=strategy_ref, enabled=True).first()
        if not strategy:
            raise ValidationError({'strategy': 'Selected strategy does not exist in the enabled strategy catalog.'})

        mode = str(data.get('mode') or 'candle_close').strip().lower()
        if mode not in {'candle_close', 'tick'}:
            raise ValidationError({'mode': 'Execution mode must be candle_close or tick.'})

        # Strategy indicators need warm-up observations, but the user-selected
        # interval is the evaluation window. Do not require 21 candles/ticks to
        # exist *inside* a short research window such as one hour of 15m data.
        # The worker loads the preceding warm-up history separately and only
        # records trades whose entry/exit timestamps remain inside this exact
        # interval.
        start_epoch = int(start_date.timestamp())
        end_epoch = int(end_date.timestamp())
        min_history = 20
        # Fetch the requested interval from the authenticated active broker before
        # deciding that history is missing. Persist only validated broker-returned
        # observations so the worker and UI share the same canonical dataset.
        broker_history_error = None
        account = get_active_account(self.request.user, request=self.request)
        if account and str(account.broker.broker_type).lower() == str(market.broker).lower():
            try:
                adapter = BrokerRegistry().adapter(account.broker, account)
                if hasattr(adapter, "get_chart_history"):
                    history_start = max(0, start_epoch - (TIMEFRAMES.get(timeframe, 1) * (min_history + 2) if mode != "tick" else 86400))
                    history = asyncio.run(adapter.get_chart_history(
                        market.symbol,
                        mode="ticks" if mode == "tick" else "candles",
                        count=1000,
                        granularity=None if mode == "tick" else TIMEFRAMES.get(timeframe),
                        start=history_start,
                        end=end_epoch,
                    ))
                    items = history.get("items", []) if isinstance(history, dict) else []
                    if mode == "tick":
                        persist_broker_tick_history(market.symbol, items)
                    else:
                        persist_broker_chart_history(market.symbol, timeframe, items)
                else:
                    broker_history_error = "The connected broker adapter does not support historical chart retrieval."
            except Exception as exc:
                broker_history_error = str(exc)[:240]
                log.exception(
                    "BACKTEST_BROKER_HISTORY_FETCH_FAILED symbol=%s timeframe=%s mode=%s start=%s end=%s",
                    market.symbol, timeframe, mode, start_epoch, end_epoch,
                    extra={"failure_code": "BROKER_HISTORY_FETCH_FAILED", "failure_stage": "broker_history_fetch"},
                )
        else:
            broker_history_error = "No matching active broker account is available for the selected instrument."

        if mode == 'tick':
            warmup_count = Tick.objects.filter(
                symbol=market, epoch__lt=start_epoch
            ).order_by('-epoch', '-id').values('id')[:min_history].count()
            evaluation_count = Tick.objects.filter(
                symbol=market, epoch__gte=start_epoch, epoch__lte=end_epoch
            ).count()
        else:
            research_data = ResearchDataService()
            try:
                warmup_count = research_data.count(
                    market.symbol, timeframe, end_epoch=start_epoch - 1,
                )
                evaluation_count = research_data.count(
                    market.symbol, timeframe, start_epoch=start_epoch, end_epoch=end_epoch,
                )
            except ValueError as exc:
                raise ValidationError({
                    "code": "HISTORICAL_DATA_VALIDATION_FAILED",
                    "user_message": "AlgoBot could not validate the historical data for this instrument and timeframe.",
                    "failure_source": "research_history",
                    "suggested_action": "Check the selected instrument and timeframe, then try again. If the problem continues, ask an administrator to inspect Mission Control.",
                    "date_range": str(exc),
                }) from exc

        if warmup_count < min_history or evaluation_count < 2:
            available_type = "ticks" if mode == "tick" else f"{timeframe} candles"
            code = "INSUFFICIENT_BROKER_HISTORY" if broker_history_error else "INSUFFICIENT_HISTORICAL_DATA"
            detail = (
                f"AlgoBot could not find enough {available_type} from the connected broker for "
                f"{market.display_name or market.symbol} between {start_date:%Y-%m-%d %H:%M} and "
                f"{end_date:%Y-%m-%d %H:%M}. It found {warmup_count} earlier observations "
                f"(needs {min_history}) and {evaluation_count} inside your selected dates (needs at least 2)."
            )
            if broker_history_error:
                detail += f" Broker history request detail: {broker_history_error}"
            log.warning(
                "BACKTEST_REJECTED code=%s source=connected_broker_history symbol=%s timeframe=%s warmup=%s/%s evaluation=%s/%s broker_detail=%s",
                code, market.symbol, timeframe, warmup_count, min_history, evaluation_count, 2,
                broker_history_error or "none",
                extra={"failure_code": code, "failure_stage": "historical_data_validation", "symbol": market.symbol, "timeframe": timeframe},
            )
            raise ValidationError({
                "code": code,
                "failure_source": "connected_broker_history",
                "user_message": "This backtest cannot start because the connected broker did not provide enough historical data for the selected dates.",
                "date_range": detail,
                "suggested_action": "Choose a shorter or more recent date range, select a supported timeframe, or reconnect the selected broker account. If the broker reports an error, open Mission Control and share the matching event with support.",
                "data_check": {"instrument": market.symbol, "timeframe": timeframe, "warmup_available": warmup_count, "warmup_required": min_history, "evaluation_available": evaluation_count, "evaluation_required": 2},
            })

        with transaction.atomic():
            user_model = self.request.user.__class__
            user_model.objects.select_for_update().get(pk=self.request.user.pk)
            duplicate = Backtest.objects.filter(
                user=self.request.user, strategy=strategy.name, symbol=symbol, timeframe=timeframe,
                start_date=start_date, end_date=end_date, mode=mode, status__in=['pending', 'running']
            ).first()
            if duplicate:
                raise ValidationError({'detail': 'An identical backtest is already queued or running.', 'code': 'DUPLICATE_BACKTEST', 'id': duplicate.pk})
            backtest = serializer.save(user=self.request.user, strategy=strategy.name, symbol=symbol, timeframe=timeframe, start_date=start_date, end_date=end_date, mode=mode, status='pending')

        self._queue(backtest)

    def perform_update(self, serializer):
        instance = self.get_object()
        with transaction.atomic():
            backtest = serializer.save(
                status='pending',
                result_snapshot={},
                result_version=instance.result_version + 1,
            )
            backtest.trades.all().delete()
            BacktestStatistics.objects.filter(backtest=backtest).delete()
        self._queue(backtest)

    def create(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        try:
            serializer.is_valid(raise_exception=True)
        except ValidationError as exc:
            # Keep validation failures actionable in server logs without logging
            # the full request body (which may contain user strategy parameters).
            log.warning(
                'BACKTEST_REJECTED stage=serializer user_id=%s errors=%s',
                getattr(request.user, 'pk', None),
                exc.detail,
                extra={
                    'user_id': getattr(request.user, 'pk', None),
                    'submitted_fields': sorted(str(key) for key in request.data.keys()) if hasattr(request.data, 'keys') else [],
                    'validation_errors': exc.detail,
                    'failure_stage': 'serializer_validation',
                },
            )
            raise
        try:
            self.perform_create(serializer)
        except ValidationError as exc:
            log.warning(
                'BACKTEST_REJECTED stage=domain user_id=%s symbol=%s timeframe=%s errors=%s',
                getattr(request.user, 'pk', None),
                str(request.data.get('symbol', ''))[:64],
                str(request.data.get('timeframe', ''))[:24],
                exc.detail,
                extra={
                    'user_id': getattr(request.user, 'pk', None),
                    'symbol': str(request.data.get('symbol', ''))[:64],
                    'timeframe': str(request.data.get('timeframe', ''))[:24],
                    'validation_errors': exc.detail,
                    'failure_stage': 'domain_validation',
                },
            )
            raise
        instance = self.get_queryset().get(pk=serializer.instance.pk)
        return response.Response(self.get_serializer(instance).data, status=status.HTTP_202_ACCEPTED, headers=self.get_success_headers(serializer.data))

    @decorators.action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        backtest = self.get_object()
        if backtest.status not in {'pending', 'running'}:
            raise ValidationError({'status': 'Only pending or running backtests can be cancelled.'})
        backtest.status = 'cancelled'
        backtest.result_snapshot = {**(backtest.result_snapshot or {}), 'status': 'cancelled', 'error': 'Cancelled by user.'}
        backtest.save(update_fields=['status', 'result_snapshot', 'updated_at'])
        BacktestClusterJob.objects.filter(backtest=backtest, status__in=['pending', 'running']).update(status='cancelled', locked_at=None)
        return response.Response(self.get_serializer(backtest).data)

    @decorators.action(detail=True, methods=['post'])
    def retry(self, request, pk=None):
        backtest = self.get_object()
        if backtest.status not in {'failed', 'cancelled'}:
            raise ValidationError({'status': 'Only failed or cancelled backtests can be retried.'})
        with transaction.atomic():
            backtest.status = 'pending'
            backtest.result_snapshot = {}
            backtest.result_version += 1
            backtest.save(update_fields=['status', 'result_snapshot', 'result_version', 'updated_at'])
        self._queue(backtest)
        return response.Response(self.get_serializer(backtest).data, status=status.HTTP_202_ACCEPTED)

    @decorators.action(detail=True, methods=['get'])
    def results(self, request, pk=None):
        backtest = self.get_object()
        data = self.get_serializer(backtest).data
        data['trades'] = BacktestTradeSerializer(backtest.trades.all(), many=True).data
        statistics = getattr(backtest, 'statistics', None)
        data['statistics'] = BacktestStatisticsSerializer(statistics).data if statistics else None
        return response.Response(data)


class StatisticsViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = BacktestStatisticsSerializer
    permission_classes = [permissions.IsAuthenticated, BrokerOnboardingRequired]

    def get_queryset(self):
        return BacktestStatistics.objects.filter(backtest__user=self.request.user)


@decorators.api_view(['POST'])
@permission_classes([permissions.IsAuthenticated, BrokerOnboardingRequired])
def optimization_start(request):
    # The current optimizer scores parameter magnitudes, not historical strategy
    # performance. Never present that heuristic as an actual backtest optimization.
    return response.Response(
        {
            'status': 'unavailable',
            'code': 'OPTIMIZATION_ENGINE_UNAVAILABLE',
            'detail': 'Parameter optimization is disabled until candidates are evaluated against the persisted historical-data backtesting engine.',
        },
        status=status.HTTP_501_NOT_IMPLEMENTED,
    )

@decorators.api_view(['GET'])
@permission_classes([permissions.IsAuthenticated, BrokerOnboardingRequired])
def optimization_results(request): return response.Response({'results':[]})

@decorators.api_view(['GET'])
@permission_classes([permissions.IsAuthenticated, BrokerOnboardingRequired])
def replay(request):
    # ReplayService currently only mutates process-local flags and does not read
    # persisted market events. Do not claim a real replay session has started.
    return response.Response(
        {
            'status': 'unavailable',
            'code': 'MARKET_REPLAY_UNAVAILABLE',
            'detail': 'Market replay is unavailable until a persisted-data replay session is connected.',
        },
        status=status.HTTP_501_NOT_IMPLEMENTED,
    )
