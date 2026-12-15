import asyncio, time
from types import SimpleNamespace
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from .services import OrderService, OrderValidationService, ExecutionQueueService, PositionService, TradeSynchronizationService
from .repositories import ExecutionLogRepository
from . import constants as c
from .models import Order
from apps.brokers.services import async_broker_adapter
from apps.brokers.exceptions import BrokerConnectionError, BrokerOrderError
from apps.brokers.models import BrokerAccount


class ExecutionEngine:
    @staticmethod
    def _canonical_candle_timeframe(timeframe):
        """Translate legacy broker/model labels to persisted market-data keys."""
        value = str(timeframe or "1m").strip()
        aliases = {
            "M1": "1m", "M2": "2m", "M5": "5m", "M10": "10m",
            "M15": "15m", "M30": "30m", "H1": "1h", "H2": "2h",
            "H4": "4h", "H8": "8h", "D1": "1d",
        }
        return aliases.get(value.upper(), value.lower())

    def _ai_market_context(self, account, symbol, timeframe='M1'):
        from apps.market_data.models import Tick, Candle
        candle_timeframe = self._canonical_candle_timeframe(timeframe)
        max_age = int(getattr(settings, 'BROKER_MARKET_DATA_MAX_AGE_SECONDS', 30)); now = timezone.now()
        tick = Tick.objects.filter(symbol__symbol=symbol).order_by('-epoch', '-received_at').first()
        if tick is not None:
            age = max(0, (now - tick.received_at).total_seconds())
            if age <= max_age:
                candles = list(reversed(list(Candle.objects.filter(symbol__symbol=symbol, timeframe=candle_timeframe).order_by('-epoch')[:60])))
                price = float(tick.quote)
                return {'market_data': {'close': price, 'open': price, 'high': price, 'low': price, 'bid': float(tick.bid) if tick.bid is not None else None, 'ask': float(tick.ask) if tick.ask is not None else None, 'spread': float(tick.spread or 0), 'volume': float(tick.volume or 0), 'source': 'persisted_broker_tick', 'age_seconds': round(age, 3)}, 'candles': [{'open': float(x.open), 'high': float(x.high), 'low': float(x.low), 'close': float(x.close), 'volume': float(x.volume or 0), 'epoch': x.epoch} for x in candles]}
        async def fetch():
            adapter = await async_broker_adapter(account)
            return await asyncio.wait_for(adapter.get_market_data(symbol), timeout=7.0)
        tick_data = asyncio.run(fetch()); price = tick_data.get('price', tick_data.get('quote'))
        if price is None: raise ValueError('Broker returned no usable market price for the selected symbol.')
        return {'market_data': {'close': price, 'open': price, 'high': price, 'low': price, 'bid': tick_data.get('bid'), 'ask': tick_data.get('ask'), 'spread': (tick_data.get('ask') - tick_data.get('bid')) if tick_data.get('ask') is not None and tick_data.get('bid') is not None else 0, 'source': 'live_broker_tick'}}

    @staticmethod
    def _assert_authoritative_account(user, account):
        if account is None or account.user_id != user.id: raise PermissionError('The selected broker account does not belong to this user')
        if not account.is_connection_eligible: raise PermissionError('The selected broker account is not connected or its credentials are not usable')
        return account

    @staticmethod
    def _assert_ai_execution_environment(account, execution_mode):
        if execution_mode != "strategy_auto":
            return
        environment = str(getattr(account, "account_type", "") or "").strip().lower()
        if environment == "demo":
            return
        if environment == "real" and bool(getattr(settings, "ALLOW_AI_LIVE_TRADING", False)):
            return
        raise PermissionError(
            "AI-assisted autonomous execution is restricted to a verified demo account. "
            "Live AI execution requires explicit ALLOW_AI_LIVE_TRADING approval after paper validation."
        )

    @staticmethod
    async def _assert_authoritative_account_async(user, account):
        if account is None or account.user_id != user.id: raise PermissionError('The selected broker account does not belong to this user')
        eligible = await asyncio.to_thread(lambda: account.is_connection_eligible)
        if not eligible: raise PermissionError('The selected broker account is not connected or its credentials are not usable')
        return account

    @staticmethod
    def _order_persistence_data(data):
        """Strip execution-only kwargs before constructing the Order model."""
        persisted = dict(data)
        risk_context = persisted.pop('risk_context', None) or {}
        priority = persisted.pop('priority', 5)
        persisted['validation_context'] = {**(persisted.get('validation_context') or {}), 'risk_context': risk_context}
        return persisted, priority, risk_context

    def place_order(self, user, **data):
        """Queued order path used by non-terminal callers."""
        account = self._assert_authoritative_account(user, data.get('broker_account'))
        persisted, priority, risk_context = self._order_persistence_data(data)
        persisted['validation_context'] = {**persisted.get('validation_context', {}), 'execution_mode': 'manual_command'}
        order = OrderService().create_order(user, **persisted); OrderValidationService().validate(order)
        from apps.risk.engine import RiskEngine
        RiskEngine().approve_or_raise(order, risk_context); ExecutionQueueService().enqueue(order, priority); return order

    def place_manual_order(self, user, **data):
        """Execute an explicit terminal Buy/Sell command synchronously.

        Manual terminal clicks are user commands, not strategy jobs. They must
        not enter the background execution queue or wait for a worker. The
        broker response is returned directly to the terminal. If the broker
        connection fails after the order is marked sent, the caller can safely
        reconcile the authoritative broker state without an automatic retry.
        """
        self._assert_authoritative_account(user, data.get('broker_account'))
        persisted, _priority, risk_context = self._order_persistence_data(data)
        persisted['validation_context'] = {**persisted.get('validation_context', {}), 'execution_mode': 'manual_command'}
        order = OrderService().create_order(user, **persisted)
        OrderValidationService().validate(order)
        from apps.risk.engine import RiskEngine
        RiskEngine().approve_or_raise(order, risk_context)
        return asyncio.run(self.execute(order))

    def place_consensus_order(self, user, *, symbol, timeframe='M1', context=None, risk_context=None, priority=5, **data):
        """Strategy-only autonomous execution path.

        This path is deliberately separate from the terminal/manual order
        command path. Existing strategy, AI-consensus and risk gates remain
        authoritative before an order can enter the execution queue.
        """
        from apps.ai_engine.services import PredictionService, RecommendationService, ConsensusDecisionGate
        account = self._assert_authoritative_account(user, data.get('broker_account'))
        self._assert_ai_execution_environment(account, "strategy_auto")
        if not str(data.get("client_request_id") or "").strip():
            raise ValueError("Strategy-autonomous orders require a stable client_request_id idempotency key.")
        context = context if context else self._ai_market_context(account, symbol, timeframe)
        prediction = PredictionService().predict(symbol, timeframe, context, user=user); recommendation = RecommendationService().recommend(symbol, prediction, user=user)
        intended = data.get('direction'); approved, reason = ConsensusDecisionGate().validate(prediction, intended)
        if not approved: raise PermissionError(reason)
        consensus = prediction.payload.get('consensus', {}) if prediction.payload else {}; direction = str(consensus.get('decision', prediction.prediction)).lower()
        if direction not in {'buy', 'sell'}: raise PermissionError('Ensemble returned a non-trade decision')
        data['direction'] = direction
        data['validation_context'] = {**(data.get('validation_context') or {}), 'ai_consensus': consensus, 'ai_prediction_id': prediction.pk, 'ai_recommendation_id': recommendation.pk, 'ai_source': 'ensemble', 'execution_mode': 'strategy_auto'}
        effective_risk = {**(risk_context or data.pop('risk_context', {}) or {}), 'ai_consensus_confidence': consensus.get('confidence', prediction.confidence), 'ai_consensus_decision': direction}
        data['validation_context'] = {**data['validation_context'], 'risk_context': effective_risk}
        order = OrderService().create_order(user, **data); OrderValidationService().validate(order)
        from apps.risk.engine import RiskEngine
        RiskEngine().approve_or_raise(order, effective_risk); ExecutionQueueService().enqueue(order, priority); return order

    def cancel_order(self, order): return OrderService().cancel(order)
    def modify_order(self, order, **changes): return OrderService().modify(order, **changes)

    @staticmethod
    def _claim_for_submission(order_id):
        """Atomically move one validated order across the broker-submit boundary."""
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order_id)
            if locked.status in {c.ORDER_STATUS_ACCEPTED, c.ORDER_STATUS_EXECUTED}:
                return locked, False
            context = locked.validation_context if isinstance(locked.validation_context, dict) else {}
            if locked.status == c.ORDER_STATUS_SENT or context.get("reconciliation_required"):
                raise BrokerConnectionError(
                    "This order may already have reached the broker; reconcile its authoritative state before any retry."
                )
            if locked.status not in {c.ORDER_STATUS_VALIDATED, c.ORDER_STATUS_QUEUED}:
                raise PermissionError(f"Order in {locked.status} state is not eligible for broker submission")
            locked.status = c.ORDER_STATUS_SENT
            locked.submitted_at = timezone.now()
            locked.save(update_fields=["status", "submitted_at", "updated_at"])
            return locked, True

    async def execute(self, order):
        if order.status in {c.ORDER_STATUS_ACCEPTED, c.ORDER_STATUS_EXECUTED}: return order
        if order.status in {c.ORDER_STATUS_CANCELLED, c.ORDER_STATUS_FAILED}: raise PermissionError(f'Cannot execute order in {order.status} state')
        if order.status == c.ORDER_STATUS_SENT or (order.validation_context or {}).get("reconciliation_required"):
            raise BrokerConnectionError("This order is awaiting broker reconciliation and cannot be submitted again.")
        account = await asyncio.to_thread(BrokerAccount.objects.select_related('broker').get, pk=order.broker_account_id, user_id=order.user_id)
        await self._assert_authoritative_account_async(order.user, account)
        validation = getattr(order, 'validation_context', {}) or {}; consensus = validation.get('ai_consensus') or {}
        self._assert_ai_execution_environment(account, validation.get('execution_mode'))
        if validation.get('execution_mode') == 'strategy_auto':
            decision = str(consensus.get('decision', '')).lower(); confidence = float(consensus.get('confidence', 0) or 0)
            if decision not in {'buy','sell'} or decision != str(order.direction).lower() or confidence < 65.0 or int(consensus.get('models_used', 0) or 0) < 1: raise PermissionError('Strategy ensemble consensus validation failed at execution boundary')
        from apps.risk.engine import RiskEngine
        RiskEngine().approve_or_raise(order, validation.get('risk_context') or validation)
        order, claimed = await asyncio.to_thread(self._claim_for_submission, order.pk)
        if not claimed:
            return order
        start = time.perf_counter()
        adapter=await async_broker_adapter(account)
        broker_order=SimpleNamespace(symbol=order.symbol,stake=order.stake,quantity=order.stake,direction=order.direction,order_type=order.order_type,price=order.price,contract_type=getattr(order,'contract_type',None),routing_context=validation)
        response = await adapter.place_order(broker_order)
        if not isinstance(response, dict):
            # The adapter may have submitted the order before returning a
            # malformed payload. Treat this as unknown broker state, never as
            # a definitive rejection eligible for automatic retry.
            order.validation_context = {
                **(order.validation_context or {}),
                "execution_state": "invalid_broker_response",
                "reconciliation_required": True,
            }
            await asyncio.to_thread(
                order.save,
                update_fields=["validation_context", "updated_at"],
            )
            raise BrokerConnectionError(
                "Broker returned an invalid execution response; reconciliation is required before retrying."
            )

        order.broker_response = response
        order.broker_reference = str(
            response.get("broker_order_id")
            or response.get("contract_id")
            or response.get("order_id")
            or ""
        )
        broker_status = str(response.get("status") or "").strip().lower()
        rejected_statuses = {"rejected", "cancelled", "expired", "failed"}

        if broker_status in {'filled', 'executed'}:
            order.status = c.ORDER_STATUS_EXECUTED
            order.executed_at = timezone.now()
            log_event = "OrderExecuted"
            log_message = f"Broker returned terminal execution status: {broker_status}"
            log_status = "success"
        elif broker_status == 'accepted' or broker_status == 'partially_filled':
            order.status = c.ORDER_STATUS_ACCEPTED
            log_event = "OrderAccepted"
            log_message = f"Broker returned non-terminal execution status: {broker_status}"
            log_status = "success"
        elif broker_status in rejected_statuses:
            order.status = c.ORDER_STATUS_FAILED
            log_event = "OrderRejected"
            log_message = f"Broker returned terminal status: {broker_status}"
            log_status = "failed"
        else:
            # An unrecognised broker response is not proof of execution. Preserve
            # the broker payload and force reconciliation instead of inventing a
            # terminal state that could cause an unsafe retry or false fill.
            context = dict(validation or {})
            context["execution_state"] = "unknown_broker_response"
            context["reconciliation_required"] = True
            order.validation_context = context
            order.status = c.ORDER_STATUS_QUEUED

            await asyncio.to_thread(
                order.save,
                update_fields=[
                    "broker_response",
                    "broker_reference",
                    "validation_context",
                    "status",
                    "updated_at",
                ],
            )
            await ExecutionLogRepository().alog(
                order,
                "ExecutionStateUnknown",
                "warning",
                "Broker returned an unrecognised execution status; reconciliation is required",
                (time.perf_counter() - start) * 1000,
                response,
            )
            raise BrokerConnectionError(
                "Broker execution state is unknown; reconciliation is required before retrying."
            )

        await asyncio.to_thread(
            order.save,
            update_fields=["broker_response", "broker_reference", "status", "executed_at", "updated_at"],
        )
        await ExecutionLogRepository().alog(
            order,
            log_event,
            log_status,
            log_message,
            (time.perf_counter() - start) * 1000,
            response,
        )
        return order

    def retry(self, order): return ExecutionQueueService().enqueue(order, queue_type='retry')
    def close_position(self, position, exit_price): return PositionService().close_position(position, exit_price)
    async def synchronize(self, broker_account): return await TradeSynchronizationService().synchronize(broker_account)
    def rollback(self, order, message='Execution rolled back'):
        order.status=c.ORDER_STATUS_FAILED; order.save(update_fields=['status','updated_at']); ExecutionLogRepository().log(order,'ExecutionFailed','failed',message); return order
