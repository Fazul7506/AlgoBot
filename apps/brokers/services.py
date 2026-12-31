import asyncio
import importlib
import logging
import time
from decimal import Decimal

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import IntegrityError, close_old_connections, transaction
from django.utils import timezone

from . import constants as c
from .exceptions import BrokerRoutingError, BrokerAuthenticationError, BrokerConnectionError, BrokerOrderError
from .models import Broker, BrokerAccount, BrokerConnection, Order, ExecutionReport, Position, TradeReconciliation
from apps.core.billing_entitlements import check

logger = logging.getLogger(__name__)


def _queue_automation_event(event_name, account, payload):
    """Publish account-scoped broker lifecycle events without blocking broker I/O."""
    if getattr(settings, "DJANGO_TESTING", False):
        return
    try:
        from apps.automation.tasks import process_event
        process_event.delay(event_name, "broker", payload, account.user_id)
    except Exception as exc:
        # Never execute a Celery task inline in a broker request. The task
        # performs database queries and can exhaust the web process's small
        # PostgreSQL connection pool during broker outages. Losing an optional
        # automation notification is safer than blocking broker lifecycle I/O;
        # the queue failure is logged with enough context to diagnose it.
        logger.warning(
            "broker_automation_event_queue_unavailable "
            "event_name=%s broker_account_id=%s user_id=%s error_type=%s "
            "automation_event_dropped=true",
            event_name,
            account.pk,
            account.user_id,
            type(exc).__name__,
            extra={
                "event_name": event_name,
                "broker_account_id": account.pk,
                "user_id": account.user_id,
                "error_type": type(exc).__name__,
                "automation_event_dropped": True,
            },
        )


class BrokerRegistry:
    adapter_paths = {'deriv': 'apps.brokers.adapters.deriv.DerivAdapter', **{broker: f'apps.brokers.adapters.{broker}.Adapter' for broker in c.SCAFFOLD_BROKERS}}
    def register(self, broker_type, adapter_cls_or_path): self.adapter_paths[broker_type] = adapter_cls_or_path
    def get(self, broker_type):
        if broker_type not in c.BROKER_TYPES:
            raise BrokerRoutingError(f"Unsupported broker type: {broker_type}")
        target = self.adapter_paths.get(broker_type)
        # Persistent registrations survive worker/process restarts. Prefer the
        # reviewed database path when one exists, while retaining built-in defaults.
        try:
            persisted = Broker.objects.filter(broker_type=broker_type).values_list("metadata", flat=True).first()
            if isinstance(persisted, dict) and persisted.get("adapter_path"):
                target = persisted["adapter_path"]
        except Exception:
            # Keep the built-in registry usable during startup/migrations when DB
            # access is not yet available; registration itself never swallows DB errors.
            pass
        if target is None:
            raise BrokerRoutingError(f"No adapter registered for broker type: {broker_type}")
        if isinstance(target, str):
            if "." not in target:
                raise BrokerRoutingError("Adapter path must be a fully-qualified class path")
            module, cls = target.rsplit(".", 1)
            target = getattr(importlib.import_module(module), cls)
            from .adapters.base import BrokerAdapter
            if not isinstance(target, type) or not issubclass(target, BrokerAdapter) or target is BrokerAdapter:
                raise BrokerRoutingError("Registered adapter must subclass BrokerAdapter")
            self.adapter_paths[broker_type] = target
        return target
    def adapter(self, broker, account=None): return self.get(broker.broker_type)(broker=broker, account=account, credentials=getattr(account, 'credentials', {}) or {})


async def async_broker_adapter(account, broker=None):
    """Resolve ORM-backed broker metadata off the event loop before adapter I/O.

    BrokerRegistry.get() reads persisted adapter metadata and an account's
    forward broker relation may be lazy. Both are synchronous ORM operations;
    resolving them inside an ASGI coroutine raises SynchronousOnlyOperation.
    Keep the existing synchronous registry API for synchronous call sites.
    """
    if broker is None:
        broker = await sync_to_async(lambda: account.broker, thread_sensitive=True)()
    return await sync_to_async(
        BrokerRegistry().adapter, thread_sensitive=True
    )(broker, account)


class BrokerManager:
    broker_catalog = {'deriv': {'name': 'Deriv', 'status': 'active', 'websocket_endpoint': settings.DERIV_PUBLIC_WS_URL, 'supports_live': True, 'auth': 'oauth'}, 'binance': {'name': 'Binance', 'auth': 'api_key_secret'}, 'bybit': {'name': 'Bybit', 'auth': 'api_key_secret'}, 'oanda': {'name': 'OANDA', 'auth': 'api_token'}, 'interactive_brokers': {'name': 'Interactive Brokers', 'auth': 'session_gateway'}, 'metatrader_gateway': {'name': 'MetaTrader Gateway', 'auth': 'username_password'}, 'dxtrade': {'name': 'DXTrade', 'auth': 'session_token'}, 'ctrader': {'name': 'cTrader', 'auth': 'oauth'}, 'alpaca': {'name': 'Alpaca', 'auth': 'api_key_secret'}, 'forex_com': {'name': 'Forex.com', 'auth': 'username_password'}, 'pepperstone': {'name': 'Pepperstone', 'auth': 'metatrader_or_ctrader'}, 'ic_markets': {'name': 'IC Markets', 'auth': 'metatrader_or_ctrader'}, 'exness': {'name': 'Exness', 'auth': 'api_key_or_session'}, 'mt4': {'name': 'MetaTrader 4', 'auth': 'username_password'}, 'mt5': {'name': 'MetaTrader 5', 'auth': 'username_password'}}
    def ensure_defaults(self):
        """Idempotently ensure every built-in broker is discoverable.

        Existing rows are intentionally preserved: catalog seeding must never
        reset admin-managed status, endpoints, metadata, or capability flags.
        """
        existing_types = set(
            Broker.objects.filter(broker_type__in=self.broker_catalog)
            .values_list('broker_type', flat=True)
        )
        missing = []
        for broker_type, data in self.broker_catalog.items():
            if broker_type in existing_types:
                continue
            missing.append(Broker(
                name=data['name'],
                broker_type=broker_type,
                status=data.get('status', 'coming_soon'),
                supports_live=data.get('supports_live', False),
                websocket_endpoint=data.get('websocket_endpoint', ''),
                metadata={
                    'auth': data['auth'],
                    'adapter_state': 'production' if broker_type in c.PRODUCTION_BROKERS else 'scaffold',
                },
            ))
        # The deterministic unique broker name makes concurrent first-page
        # requests safe while avoiding one SELECT per broker on every page load.
        if missing:
            Broker.objects.bulk_create(missing, ignore_conflicts=True)
    def register_broker(self, broker_type, adapter_path, **metadata):
        """Persist a validated adapter path without enabling or promoting live trading."""
        if broker_type not in c.BROKER_TYPES:
            raise BrokerRoutingError(f"Unsupported broker type: {broker_type}")
        if not isinstance(adapter_path, str) or "." not in adapter_path or len(adapter_path) > 240:
            raise BrokerRoutingError("adapter_path must be a fully-qualified adapter class path")
        module_name, class_name = adapter_path.rsplit(".", 1)
        if not module_name.startswith("apps.brokers.adapters."):
            raise BrokerRoutingError("Adapters must live under apps.brokers.adapters")
        try:
            adapter_cls = getattr(importlib.import_module(module_name), class_name)
            from .adapters.base import BrokerAdapter
            if not isinstance(adapter_cls, type) or not issubclass(adapter_cls, BrokerAdapter) or adapter_cls is BrokerAdapter:
                raise TypeError
            if getattr(adapter_cls, "broker_type", broker_type) not in ("base", broker_type):
                raise TypeError
            if getattr(adapter_cls, "__abstractmethods__", None):
                raise TypeError
        except Exception:
            raise BrokerRoutingError("Adapter path must resolve to a concrete BrokerAdapter for this broker type") from None
        broker = Broker.objects.filter(broker_type=broker_type).first()
        if broker is None:
            broker_name = str(metadata.pop("name", broker_type.replace("_", " ").title())).strip()
            if not broker_name:
                raise BrokerRoutingError("Broker name is required")
            broker = Broker.objects.create(
                name=broker_name,
                broker_type=broker_type,
                status="coming_soon",
                supports_live=False,
                metadata={"adapter_state": "registered", "adapter_path": adapter_path, **metadata},
            )
        else:
            current = dict(broker.metadata or {})
            current.update(metadata)
            current.update({"adapter_state": "registered", "adapter_path": adapter_path})
            broker.metadata = current
            # Registration does not alter status or live-trading capability.
            broker.save(update_fields=["metadata"])
        BrokerRegistry().register(broker_type, adapter_cls)
        return broker
    def enable(self, broker): broker.status = 'active'; broker.save(update_fields=['status']); return broker
    def disable(self, broker): broker.status = 'disabled'; broker.save(update_fields=['status']); return broker
    async def reconnect(self, broker, account=None):
        if account is None: raise BrokerRoutingError('An account-scoped broker connection is required')
        await BrokerConnectionService().disconnect(broker, account); return await BrokerConnectionService().connect(broker, account)
    async def monitor_health(self, broker, account=None): return await BrokerConnectionService().heartbeat(broker, account)
    async def failover(self, order): return FailoverService().fallback_account(order)


class BrokerConnectionService:
    async def connect(self, broker, account=None):
        if account is None: raise BrokerRoutingError('An account-scoped broker connection is required')
        adapter = await async_broker_adapter(account, broker)
        verification = await adapter.connect()
        verified_account_id = str(verification.get('account_id') or '').strip()
        # Never silently rewrite the user's selected account to a different
        # provider account returned by a shared OAuth token.
        if broker.broker_type == 'deriv':
            if not verified_account_id or verified_account_id != str(account.account_id):
                raise BrokerAuthenticationError('Deriv verified a different account than the one selected. Reconnect that specific account.')
            from .adapters.deriv import _normalize_is_virtual
            configured_type = str(account.account_type or '').lower().strip()
            provider_virtual = _normalize_is_virtual(verification.get('is_virtual'))
            provider_type = 'demo' if provider_virtual is True else 'real' if provider_virtual is False else ''
            if configured_type in {'demo', 'real'} and provider_type and configured_type != provider_type:
                raise BrokerAuthenticationError('Deriv account type verification did not match the selected demo/real account.')
        latency = await adapter.ping()
        if verification.get('balance') is not None: account.balance = verification['balance']
        if verification.get('currency'): account.currency = verification['currency']
        avatar_url = verification.get('avatar_url')
        credentials = dict(account.credentials or {})
        if broker.broker_type == 'deriv' and provider_virtual is not None:
            credentials['account_type'] = 'demo' if provider_virtual else 'real'
        credentials['connection_health'] = 'verified'
        if avatar_url: credentials['avatar_url'] = str(avatar_url)
        # Connection verification is not a complete financial snapshot.
        # Clear any previous freshness marker until sync_account obtains the
        # provider's authoritative balance, equity and margin fields.
        account.credentials = credentials; account.status = 'active'; account.last_synced_at = None
        await sync_to_async(account.save)(update_fields=['balance', 'currency', 'credentials', 'status', 'last_synced_at'])
        connection, _ = await sync_to_async(BrokerConnection.objects.update_or_create)(broker_account=account, defaults={'broker': broker, 'status': 'connected', 'latency': latency, 'last_ping': timezone.now(), 'connected_at': timezone.now()})
        await sync_to_async(_queue_automation_event, thread_sensitive=False)(
            "BrokerConnected", account,
            {"broker_type": broker.broker_type, "broker_name": broker.name, "broker_account_pk": account.pk,
             "broker_account_id": account.account_id, "account_type": account.account_type},
        )
        return connection

    async def connect_and_sync(self, broker, account):
        """Use the canonical account-scoped connection and snapshot pipeline."""
        if account is None:
            raise BrokerRoutingError('An account-scoped broker connection is required')
        connection = await self.connect(broker, account)
        synced_account, snapshot = await SynchronizationService().sync_account(account)
        return connection, synced_account, snapshot

    async def disconnect(self, broker, account=None):
        if account is None: raise BrokerRoutingError('An account-scoped broker connection is required')
        adapter = await async_broker_adapter(account, broker)
        await adapter.disconnect(); account.status = 'disabled'
        await sync_to_async(account.save)(update_fields=['status'])
        connection, _ = await sync_to_async(BrokerConnection.objects.update_or_create)(broker_account=account, defaults={'broker': broker, 'status': 'disconnected'})
        await sync_to_async(_queue_automation_event, thread_sensitive=False)(
            "BrokerDisconnected", account,
            {"broker_type": broker.broker_type, "broker_name": broker.name, "broker_account_pk": account.pk,
             "broker_account_id": account.account_id, "account_type": account.account_type},
        )
        return connection
    async def heartbeat(self, broker, account=None):
        if account is None: raise BrokerRoutingError('An account-scoped broker connection is required')
        adapter = await async_broker_adapter(account, broker); data = await adapter.health_check(); latency = await adapter.ping()
        connection, _ = await sync_to_async(BrokerConnection.objects.update_or_create)(broker_account=account, defaults={'broker': broker, 'status': 'connected', 'latency': latency, 'last_ping': timezone.now(), 'heartbeat': data})
        return connection


class AuthenticationService:
    async def authenticate(self, account):
        adapter = await async_broker_adapter(account)
        return await adapter.authenticate()

    async def refresh_token(self, account):
        adapter = await async_broker_adapter(account)
        return await adapter.refresh_token()


class LatencyService:
    async def measure(self, broker, account=None):
        if account is None: raise BrokerRoutingError('An account-scoped broker connection is required')
        adapter = await async_broker_adapter(account, broker)
        latency = await adapter.ping()
        await sync_to_async(BrokerConnection.objects.update_or_create)(broker_account=account, defaults={'broker': broker, 'latency': latency, 'last_ping': timezone.now(), 'status': 'connected'})
        return latency


class MarketDataFreshnessService:
    """Authoritative freshness gate for execution; never fabricates a quote."""
    def __init__(self, max_age_seconds=None):
        self.max_age_seconds = int(max_age_seconds if max_age_seconds is not None else getattr(settings, 'BROKER_MARKET_DATA_MAX_AGE_SECONDS', 30))

    def latest(self, symbol):
        from apps.market_data.models import MarketSnapshot
        snapshot = MarketSnapshot.objects.filter(symbol__symbol=symbol).first()
        if snapshot is None:
            raise BrokerRoutingError(f'No persisted market snapshot is available for {symbol}')
        age = max(0, (timezone.now() - snapshot.timestamp).total_seconds())
        if age > self.max_age_seconds:
            raise BrokerRoutingError(f'Market data for {symbol} is stale ({int(age)}s old; limit {self.max_age_seconds}s)')
        return snapshot


class SmartOrderRouter:
    def route(self, user, symbol=None, mode='latency'):
        qs = BrokerAccount.objects.select_related('broker').filter(user=user, status='active', broker__status='active')
        candidates = [account for account in qs if account.is_connection_eligible]
        if not candidates: raise BrokerRoutingError('No active broker accounts are available')
        def score(account):
            conn = BrokerConnection.objects.filter(broker_account=account).order_by('-updated_at').first()
            return (conn.latency if conn else 999999, account.broker.name, account.account_id)
        return sorted(candidates, key=score)[0]


class OrderManagementSystem:
    TERMINAL_STATUSES = {'filled', 'executed', 'partially_filled', 'rejected', 'cancelled', 'expired', 'closed', 'failed', 'reconciled'}
    RETRYABLE_STATUSES = {'failed', 'rejected'}
    def create(self, user, **data):
        account = data.get('account') or SmartOrderRouter().route(user, data.get('symbol'))
        if account.user_id != user.id: raise BrokerRoutingError('The selected broker account does not belong to this user')
        if not account.is_connection_eligible: raise BrokerRoutingError('The selected broker account does not have usable broker credentials')
        self._validate_environment(account, data.get('routing_context') or {})
        order = Order.objects.create(user=user, broker=account.broker, account=account, status='created', **{k: v for k, v in data.items() if k != 'account'})
        order.status = 'validated'; order.save(update_fields=['status', 'updated_at']); return order
    def _validate_environment(self, account, routing):
        verified = account.account_type
        requested = str(routing.get('account_type') or '').lower().strip()
        if not verified:
            raise BrokerRoutingError('Broker account environment has not been verified; synchronize the account before trading.')
        if requested and requested != verified:
            raise BrokerRoutingError(f'Execution environment mismatch: selected account is {verified}, request asked for {requested}.')
        if verified == 'real':
            if not bool(getattr(account.broker, 'is_live_trading_supported', False)):
                raise BrokerRoutingError('The selected broker account is real-money but this broker is not live-trading capable.')
            if not bool(getattr(settings, 'ALLOW_LIVE_TRADING', False)):
                raise BrokerRoutingError('Live-money trading is disabled by platform configuration.')
    def approve(self, order): order.status = 'approved'; order.save(update_fields=['status', 'updated_at']); return order
    def queue(self, order): order.status = 'queued'; order.save(update_fields=['status', 'updated_at']); return order
    def cancel(self, order): order.status = 'cancelled'; order.save(update_fields=['status', 'updated_at']); return order


class ExecutionManagementSystem:
    @staticmethod
    def _claim_for_submission(order_id):
        """Atomically claim an approved broker order exactly once."""
        with transaction.atomic():
            locked = Order.objects.select_for_update().get(pk=order_id)
            if locked.status in OrderManagementSystem.TERMINAL_STATUSES:
                return locked, False
            routing = locked.routing_context if isinstance(locked.routing_context, dict) else {}
            if locked.status in {"pending", "submitted"} or routing.get("reconciliation_required"):
                raise BrokerConnectionError(
                    "Broker submission state is unresolved; reconcile the existing order before retrying."
                )
            if locked.status not in {"approved", "queued"}:
                raise BrokerOrderError(f"Broker order in {locked.status} state is not eligible for submission")
            locked.status = "submitted"
            locked.submitted_at = timezone.now()
            locked.save(update_fields=["status", "submitted_at", "updated_at"])
            return locked, True

    async def _mark_connection_issue(self, order, state):
        context = dict(order.routing_context or {})
        context['execution_state'] = state
        context['reconciliation_required'] = True
        order.status = 'pending'
        order.routing_context = context
        await sync_to_async(order.save)(update_fields=['status', 'routing_context', 'updated_at'])
        await sync_to_async(BrokerConnection.objects.filter(broker_account=order.account).update)(status='degraded', updated_at=timezone.now())

    async def execute(self, order):
        order, claimed = await sync_to_async(self._claim_for_submission, thread_sensitive=True)(order.pk)
        if not claimed:
            report = await sync_to_async(order.execution_reports.order_by("-id").first, thread_sensitive=True)()
            if report is not None:
                return report
            raise BrokerConnectionError("This broker order is already terminal or unresolved; it will not be submitted again.")
        start = time.perf_counter()
        adapter = await async_broker_adapter(order.account, order.broker); timeout = float(getattr(settings, 'BROKER_ORDER_TIMEOUT_SECONDS', 20))
        try:
            result = await asyncio.wait_for(adapter.place_order(order), timeout=timeout)
        except asyncio.TimeoutError as exc:
            await self._mark_connection_issue(order, 'unknown_timeout')
            await sync_to_async(TradeReconciliation.objects.create)(broker=order.broker, trade={'algobot_order_id': order.pk, 'order_id': order.pk, 'client_order_id': order.client_order_id, 'state': 'unknown_timeout'}, matched=False, difference={'order': 'broker_response_unknown'}, repaired=False)
            raise BrokerConnectionError('Broker order placement timed out; execution state is unknown and must be reconciled before retrying.') from exc
        except BrokerAuthenticationError:
            order.status = 'rejected'; await sync_to_async(order.save)(update_fields=['status', 'updated_at']); raise
        except BrokerConnectionError:
            await self._mark_connection_issue(order, 'unknown_connection_error')
            await sync_to_async(TradeReconciliation.objects.create)(broker=order.broker, trade={'algobot_order_id': order.pk, 'order_id': order.pk, 'client_order_id': order.client_order_id, 'state': 'unknown_connection_error'}, matched=False, difference={'order': 'broker_response_unknown'}, repaired=False)
            raise
        except BrokerOrderError:
            order.status = 'rejected'; await sync_to_async(order.save)(update_fields=['status', 'updated_at']); raise
        except Exception:
            order.status = 'failed'; await sync_to_async(order.save)(update_fields=['status', 'updated_at']); raise
        if not isinstance(result, dict):
            await self._mark_connection_issue(order, 'malformed_broker_response')
            await sync_to_async(TradeReconciliation.objects.create)(
                broker=order.broker,
                trade={'algobot_order_id': order.pk, 'order_id': order.pk, 'client_order_id': order.client_order_id, 'state': 'malformed_broker_response'},
                matched=False,
                difference={'order': 'broker_response_invalid'},
                repaired=False,
            )
            raise BrokerConnectionError('Broker returned an invalid order response; execution state is unknown and must be reconciled before retrying.')
        reported_status = str(result.get('status') or '').strip().lower()
        if reported_status in {'rejected', 'failed', 'error'}:
            order.status = 'rejected' if reported_status == 'rejected' else 'failed'
            await sync_to_async(order.save)(update_fields=['status', 'updated_at'])
            raise BrokerOrderError(str(result.get('detail') or result.get('message') or 'Broker rejected the order.'))
        broker_order_id = str(result.get('broker_order_id') or '').strip()
        if not broker_order_id:
            await self._mark_connection_issue(order, 'missing_broker_order_id')
            await sync_to_async(TradeReconciliation.objects.create)(
                broker=order.broker,
                trade={'algobot_order_id': order.pk, 'order_id': order.pk, 'client_order_id': order.client_order_id, 'state': 'missing_broker_order_id', 'broker_response': result},
                matched=False,
                difference={'order': 'broker_order_id_missing'},
                repaired=False,
            )
            raise BrokerConnectionError('Broker returned no order identifier; execution state is unknown and must be reconciled before retrying.')
        if reported_status not in {'filled', 'executed', 'partially_filled', 'pending', 'submitted', 'queued', 'open'}:
            await self._mark_connection_issue(order, 'unrecognized_broker_status')
            await sync_to_async(TradeReconciliation.objects.create)(
                broker=order.broker,
                trade={'algobot_order_id': order.pk, 'order_id': order.pk, 'client_order_id': order.client_order_id, 'state': 'unrecognized_broker_status', 'broker_response': result},
                matched=False,
                difference={'order': 'broker_status_unrecognized'},
                repaired=False,
            )
            raise BrokerConnectionError('Broker returned an unrecognized order status; execution state is unknown and must be reconciled before retrying.')
        latency = (time.perf_counter() - start) * 1000; status_value = 'filled' if reported_status in ['filled', 'executed'] else reported_status
        requested = order.price or Decimal('0'); executed_value = result.get('execution_price'); executed = Decimal(str(executed_value if executed_value is not None else requested or 0)); slippage = executed - requested
        order.status = status_value; order.broker_order_id = broker_order_id; update_fields = ['status', 'broker_order_id', 'updated_at']
        if status_value in {'filled', 'executed', 'partially_filled'}: order.executed_at = timezone.now(); update_fields.append('executed_at')
        await sync_to_async(order.save)(update_fields=update_fields)
        report = await sync_to_async(ExecutionReport.objects.create)(
            order=order, execution_price=executed, requested_price=requested, slippage=slippage,
            latency=result.get('latency', latency), fees=Decimal(str(result.get('fees', 0))),
            status=status_value, raw_report=result,
        )
        try:
            routing_context = order.routing_context if isinstance(order.routing_context, dict) else {}
            prediction_id = routing_context.get("prediction_id")
            from apps.ai_engine.decision_tape import record_signal_event
            from apps.ai_engine.models import Prediction
            prediction = await sync_to_async(Prediction.objects.filter(pk=prediction_id).first)() if prediction_id else None
            correlation_id = f"prediction:{prediction.pk}" if prediction else str(routing_context.get("correlation_id") or f"broker-order:{order.pk}")
            await sync_to_async(record_signal_event, thread_sensitive=True)(
                event_type="broker_execution_report", status=status_value,
                correlation_id=correlation_id, user=order.user, prediction=prediction,
                decision=order.direction, reason="Broker execution report persisted",
                broker_order_id=str(order.broker_order_id or ""), broker_report_id=str(report.pk),
                broker_latency_ms=float(result.get("latency") or latency or 0),
                payload={"broker_type": order.broker.broker_type, "symbol": order.symbol,
                         "status": status_value, "execution_price": str(executed),
                         "requested_price": str(requested), "fees": str(result.get("fees", 0))},
            )
        except Exception:
            import logging
            logging.getLogger(__name__).exception("signal decision tape broker report persistence failed", extra={"broker_order_id": order.pk})
        if status_value == "filled":
            routing = order.routing_context if isinstance(order.routing_context, dict) else {}
            automation = routing.get("automation") if isinstance(routing.get("automation"), dict) else {}
            event_payload = {
                "order_id": order.pk, "broker_order_id": order.broker_order_id,
                "broker_type": order.broker.broker_type, "broker_account_pk": order.account_id,
                "broker_account_id": order.account.account_id, "symbol": order.symbol,
                "direction": order.direction, "contract_type": order.contract_type,
                "stake": str(order.stake), "execution_price": str(executed),
                "profit": result.get("profit"), "origin_workflow_id": automation.get("workflow_id"),
                "automation_depth": automation.get("depth", 0),
            }
            await sync_to_async(_queue_automation_event, thread_sensitive=False)("TradeExecuted", order.account, event_payload)
        return report


class ExecutionEngine:
    def submit(self, user, **data):
        from apps.risk.engine import RiskEngine

        routing = dict(data.get('routing_context') or {})
        account = data.get('account') or SmartOrderRouter().route(user, data.get('symbol'))
        client_order_id = str(data.get('client_order_id') or '').strip()
        if (routing.get('ai_assisted') or routing.get('automation')) and not client_order_id:
            raise BrokerRoutingError('AI-assisted and automated broker submissions require a stable client_order_id idempotency key.')
        if account.user_id != user.id: raise BrokerRoutingError('The selected broker account does not belong to this user')
        if not account.is_connection_eligible: raise BrokerRoutingError('The selected broker account is not connected or its credentials are not usable')
        verified_environment = account.account_type
        requested_environment = str(routing.get('account_type') or '').lower().strip()
        if requested_environment and requested_environment != verified_environment:
            raise BrokerRoutingError(f'Execution environment mismatch: selected account is {verified_environment}, request asked for {requested_environment}.')
        if verified_environment == 'real':
            if not bool(getattr(account.broker, 'is_live_trading_supported', False)):
                raise BrokerRoutingError('The selected broker account is real-money but this broker is not live-trading capable.')
            if not bool(getattr(settings, 'ALLOW_LIVE_TRADING', False)):
                raise BrokerRoutingError('Live-money trading is disabled by platform configuration.')
        if client_order_id:
            existing = Order.objects.filter(user=user, account=account, client_order_id=client_order_id).order_by('-id').first()
            if existing:
                report = existing.execution_reports.order_by('-id').first()
                if report and existing.status in OrderManagementSystem.TERMINAL_STATUSES: return report
                if existing.status in {'pending', 'submitted', 'queued', 'approved'}:
                    raise BrokerRoutingError(f'Duplicate client order id {client_order_id}; the existing order has unresolved execution state and must be reconciled before retrying.')
                if existing.status in OrderManagementSystem.RETRYABLE_STATUSES and not existing.broker_order_id:
                    raise BrokerRoutingError(
                        f'Previous order {client_order_id} was definitively rejected. Use a new client_order_id for a distinct retry.'
                    )
                raise BrokerRoutingError(f'Duplicate client order id {client_order_id}; the existing order already has execution state.')

        symbol = data.get('symbol')
        if symbol:
            MarketDataFreshnessService().latest(symbol)

        if routing.get('ai_assisted'):
            from apps.ai_engine.services import AIEngine
            from apps.market_data.services import MarketDataService
            if not symbol: raise BrokerRoutingError('AI-assisted execution requires a broker symbol')
            tick = MarketDataService().history.tick_history(symbol, limit=1).first()
            if tick is None: raise BrokerRoutingError('AI-assisted execution requires fresh normalized market data')
            spread = float(tick.ask - tick.bid) if tick.bid is not None and tick.ask is not None else 0
            ctx = {'market_data': {'close': float(tick.quote), 'open': float(tick.quote), 'high': float(tick.quote), 'low': float(tick.quote), 'spread': spread}}
            analysis = AIEngine().analyze(symbol, routing.get('timeframe', 'M1'), ctx, user=user)
            recommendation = analysis['recommendation']
            minimum_confidence = float(routing.get('minimum_ai_confidence', 65))
            if recommendation.confidence < minimum_confidence or recommendation.recommendation == 'WAIT': raise BrokerRoutingError(f'AI gate blocked the order: {recommendation.recommendation} at {recommendation.confidence:.1f}% confidence')
            direction = str(data.get('direction', '')).upper()
            if direction in {'BUY', 'CALL', 'RISE'} and recommendation.recommendation != 'BUY': raise BrokerRoutingError('AI gate rejected a BUY/CALL order')
            if direction in {'SELL', 'PUT', 'FALL'} and recommendation.recommendation != 'SELL': raise BrokerRoutingError('AI gate rejected a SELL/PUT order')
            routing['ai_decision'] = {'recommendation': recommendation.recommendation, 'confidence': recommendation.confidence, 'prediction': analysis['prediction'].prediction}
            routing['ai_consensus'] = (analysis['prediction'].payload or {}).get('consensus', {})
            routing['prediction_id'] = analysis['prediction'].pk
            data['routing_context'] = routing

        routing['account_type'] = verified_environment
        data['routing_context'] = routing
        data['account'] = account
        try:
            order = OrderManagementSystem().create(user, **data)
        except IntegrityError as exc:
            if client_order_id: raise BrokerRoutingError(f'Duplicate client order id {client_order_id}; the existing order wins the idempotency race.') from exc
            raise

        try:
            RiskEngine().approve_or_raise(order, context={})
        except PermissionError as exc:
            order.status = 'rejected'
            order.routing_context = {**(order.routing_context or {}), 'risk_gate': {'approved': False, 'reason': str(exc)}}
            order.save(update_fields=['status', 'routing_context', 'updated_at'])
            raise BrokerRoutingError(f'Risk gate blocked the order: {exc}') from exc

        order = OrderManagementSystem().queue(OrderManagementSystem().approve(order))
        return asyncio.run(ExecutionManagementSystem().execute(order))


class SynchronizationService:
    async def sync_account(self, account):
        if account.status in {'disabled', 'suspended'}: raise BrokerRoutingError('This broker account is not connected')
        broker = await sync_to_async(lambda: account.broker, thread_sensitive=True)()
        adapter = await async_broker_adapter(account, broker); data = await adapter.get_balance(); fields = []; provider_account_id = data.get('account_id'); broker_account_id = provider_account_id or account.account_id
        if broker.broker_type == 'deriv':
            if not provider_account_id or str(provider_account_id) != str(account.account_id):
                raise BrokerAuthenticationError('Deriv did not confirm the exact requested account during snapshot synchronization. The selected account was not changed.')
            provider_type = str(data.get('account_type') or '').lower().strip()
            expected_type = str(account.account_type or '').lower().strip()
            if provider_type not in {'demo', 'real'}:
                raise BrokerAuthenticationError('Deriv did not confirm whether the requested account is DEMO or REAL. Reconnect and verify the account before switching.')
            if expected_type not in {'demo', 'real'} or provider_type != expected_type:
                raise BrokerAuthenticationError('Deriv account type verification did not match the selected DEMO/REAL environment. The selected account was not changed.')
        elif broker_account_id and broker_account_id != account.account_id:
            account.account_id = broker_account_id; fields.append('account_id')
        if not any(data.get(field) is not None for field in ('balance', 'equity', 'margin', 'free_margin')):
            raise BrokerConnectionError('The broker did not return an authoritative financial snapshot for this account.')
        for f in ['balance', 'equity', 'margin', 'free_margin', 'currency']:
            if data.get(f) is not None: setattr(account, f, data[f]); fields.append(f)
        credentials = dict(account.credentials or {})
        # Record exactly which financial fields the provider supplied in this
        # successful snapshot. Model defaults (zero/blank) are storage values,
        # never evidence that the broker returned those values.
        credentials['financial_snapshot_fields'] = [
            field for field in ('balance', 'currency', 'equity', 'margin', 'free_margin')
            if data.get(field) is not None
        ]
        if data.get('account_type') in {'demo', 'real'}: credentials['account_type'] = str(data['account_type']).lower()
        if data.get('avatar_url'): credentials['avatar_url'] = str(data['avatar_url'])
        if credentials != (account.credentials or {}): account.credentials = credentials; fields.append('credentials')
        account.status = 'active'; account.last_synced_at = timezone.now(); fields.extend(['status', 'last_synced_at'])
        # Keep ORM work in a short-lived worker connection. With ASGI, a
        # thread_sensitive=False executor can otherwise retain one pooled
        # PostgreSQL connection per worker thread and exhaust a small pool.
        def persist_account_state():
            close_old_connections()
            try:
                account.save(update_fields=list(dict.fromkeys(fields)))
                now = timezone.now()
                BrokerConnection.objects.update_or_create(
                    broker_account=account,
                    defaults={
                        'broker': broker,
                        'status': 'connected',
                        'last_ping': now,
                        'connected_at': now,
                    },
                )
            finally:
                close_old_connections()

        await sync_to_async(persist_account_state, thread_sensitive=False)()
        return account, data


class ReconciliationService:
    def reconcile_order(self, order, broker_trade=None, repair=True):
        expected_reference = str(order.broker_order_id or '')
        observed_reference = str((broker_trade or {}).get('broker_order_id') or (broker_trade or {}).get('order_id') or '')
        matched = bool(expected_reference and observed_reference and expected_reference == observed_reference)
        diff = {} if matched else {'order': 'missing_or_mismatched', 'expected_reference': expected_reference, 'observed_reference': observed_reference}
        trade_payload = dict(broker_trade or {})
        trade_payload['algobot_order_id'] = order.pk
        rec = TradeReconciliation.objects.create(broker=order.broker, trade=trade_payload, matched=matched, difference=diff, repaired=False)
        if matched:
            if order.status == 'pending':
                order.status = 'reconciled'; order.save(update_fields=['status', 'updated_at'])
        elif repair:
            context = dict(order.routing_context or {})
            context['reconciliation'] = {'required': True, 'difference': diff}
            order.routing_context = context
            order.status = 'pending'
            order.save(update_fields=['status', 'routing_context', 'updated_at'])
        return rec


class BrokerHealthService:
    def summary(self, user=None):
        qs = BrokerAccount.objects.filter(status='active', broker__status='active') if user is None else BrokerAccount.objects.filter(user=user, status='active', broker__status='active')
        connected_qs = qs.filter(connections__status='connected').distinct()
        return {'brokers': qs.values('broker_id').distinct().count(), 'connected': connected_qs.count(), 'accounts': [{'id': a.id, 'broker': a.broker.name, 'account_id': a.account_id, 'status': 'connected' if a.is_connected else 'disconnected', 'last_synced_at': a.last_synced_at.isoformat() if a.last_synced_at else None} for a in qs.select_related('broker')]}


class FailoverService:
    def fallback_account(self, order): return SmartOrderRouter().route(order.user, order.symbol)


class PositionService:
    def exposure(self, account): return Position.objects.filter(account=account, status='open')
