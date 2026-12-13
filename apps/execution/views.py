from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone as dt_timezone
import logging
import asyncio
import contextvars
from django.conf import settings
from django.utils import timezone
from rest_framework import viewsets, permissions, decorators, response, status
from rest_framework.exceptions import ValidationError
from rest_framework.pagination import PageNumberPagination
from django.db import transaction
from django.db.models import Q
from .models import Order, ExecutionLog, ReconciliationEvent, BrokerTradeHistory, ExecutionQueue
from . import constants as c
from .exceptions import OrderValidationError
from apps.brokers.models import Position
from .serializers import OrderSerializer, PositionSerializer, ExecutionLogSerializer, ReconciliationEventSerializer, BrokerTradeHistorySerializer
from .engine import ExecutionEngine
from apps.brokers.exceptions import BrokerAuthenticationError, BrokerConnectionError, BrokerOrderError, BrokerRoutingError
from apps.core.billing_entitlements import check, check_live_order, effective_plan
from apps.core.account_context import get_active_account
from .trade_history import DerivTradeHistoryService, TradeHistorySyncError
from apps.brokers.position_sync import BrokerPositionSyncService, PositionSyncError
from apps.brokers.services import BrokerRegistry
from apps.core.permissions import BrokerOnboardingRequired

log = logging.getLogger(__name__)


def _run_in_isolated_context(coro):
    """Run async broker work without inheriting asgiref's thread-sensitive executor."""
    return contextvars.Context().run(asyncio.run, coro)

class OrderViewSet(viewsets.ModelViewSet):
    serializer_class = OrderSerializer
    permission_classes = [permissions.IsAuthenticated, BrokerOnboardingRequired]
    def get_queryset(self):
        queryset = Order.objects.filter(user=self.request.user)
        if str(self.request.query_params.get('account_scope') or '').lower() == 'active':
            account = get_active_account(self.request.user, request=self.request)
            return queryset.filter(broker_account=account) if account else queryset.none()
        return queryset
    @staticmethod
    def _environment(account): return str(getattr(account, 'account_type', '') or '').lower().strip() if account else ''
    def _server_selected_account(self, request):
        account = get_active_account(request.user, request=request)
        if account is None:
            return None, response.Response({
                'status': 'rejected',
                'code': 'ACTIVE_BROKER_ACCOUNT_REQUIRED',
                'detail': 'Select and synchronize a broker account before requesting an order action.',
                'retryable': False,
            }, status=status.HTTP_409_CONFLICT)
        supplied = request.data.get('broker_account')
        if supplied not in (None, '') and str(supplied) != str(account.pk):
            return None, response.Response({
                'status': 'rejected',
                'code': 'ORDER_ACCOUNT_CONTEXT_MISMATCH',
                'detail': 'The submitted account does not match the server-selected active broker account.',
                'retryable': False,
            }, status=status.HTTP_409_CONFLICT)
        return account, None

    @staticmethod
    def _safe_client_context(data, account):
        context = data.get('routing_context') or data.get('validation_context') or {}
        environment = str(getattr(account, 'account_type', '') or OrderViewSet._environment(account)).lower().strip()
        return {
            'broker_source': 'connected_broker',
            'contract_type': str(data.get('contract_type') or '').strip().upper(),
            'underlying_symbol': str(data.get('symbol') or '').strip(),
            'selected_strategy': data.get('strategy') or None,
            'trigger': 'manual_terminal_command',
            'execution_mode': 'manual_command',
            'signal_id': context.get('signal_id'),
            'authoritative_account_id': account.id if account else None,
            'currency': str(getattr(account, 'currency', '') or '').upper(),
            'account_type': environment,
            'duration': data.get('duration'),
            'duration_unit': data.get('duration_unit') or '',
        }
    def create(self, request, *args, **kwargs):
        if not isinstance(request.data, dict):
            return response.Response({'status':'rejected','code':'ORDER_PAYLOAD_INVALID','detail':'A JSON object is required.'}, status=status.HTTP_400_BAD_REQUEST)
        active_account, account_error = self._server_selected_account(request)
        if account_error:
            return account_error
        client_request_id = str(request.data.get('client_request_id') or request.data.get('client_order_id') or '').strip()
        if client_request_id:
            existing = Order.objects.filter(user=request.user, client_request_id=client_request_id).first()
            if existing:
                if str(existing.broker_account_id) != str(active_account.pk):
                    return response.Response({'status':'rejected','code':'CLIENT_REQUEST_ACCOUNT_MISMATCH','detail':'This client request ID belongs to a different broker account and cannot be replayed in the current account context.','retryable':False}, status=status.HTTP_409_CONFLICT)
                return response.Response(self.get_serializer(existing).data, status=status.HTTP_200_OK)
        allowed_orders, used_orders, order_limit = check(request.user, 'orders')
        if not allowed_orders:
            plan = effective_plan(request.user)
            return response.Response({'status':'rejected','code':'ORDER_LIMIT_REACHED','detail':f'Your {plan.name} order allowance has been reached for today.','plan':plan.key,'used':used_orders,'limit':order_limit}, status=status.HTTP_429_TOO_MANY_REQUESTS)
        order_payload = dict(request.data)
        order_payload['broker_account'] = active_account.pk
        serializer = self.get_serializer(data=order_payload); serializer.is_valid(raise_exception=True)
        data = dict(serializer.validated_data); account = data.get('broker_account'); environment = self._environment(account); data['validation_context'] = self._safe_client_context(request.data, account)
        if environment == 'real':
            allowed, used, limit = check_live_order(request.user)
            if not allowed: return response.Response({'status':'rejected','code':'LIVE_ORDER_LIMIT_REACHED','detail':f'Your {effective_plan(request.user).name} live-trading allowance has been reached for today.','plan':effective_plan(request.user).key,'used':used,'limit':limit}, status=status.HTTP_429_TOO_MANY_REQUESTS)
            if not bool(getattr(settings, 'ALLOW_LIVE_TRADING', False)): return response.Response({'status':'rejected','code':'LIVE_TRADING_DISABLED','detail':'Live-money trading is disabled by platform configuration.'}, status=status.HTTP_409_CONFLICT)
        try:
            order = ExecutionEngine().place_manual_order(request.user, **data)
        except PermissionError as exc: return response.Response({'status':'rejected','code':'ORDER_GATE_REJECTED','detail':str(exc)}, status=status.HTTP_409_CONFLICT)
        except BrokerAuthenticationError as exc:
            log.warning('Terminal broker authentication failed', extra={'user_id':request.user.id,'account_id':getattr(account,'id',None)})
            return response.Response({'status':'unknown','code':'BROKER_AUTHENTICATION_FAILED','detail':str(exc),'retryable':False,'reconcile_required':True}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except BrokerConnectionError as exc:
            log.warning('Terminal broker connection failed', extra={'user_id':request.user.id,'account_id':getattr(account,'id',None)})
            return response.Response({'status':'unknown','code':'BROKER_EXECUTION_STATE_UNKNOWN','detail':str(exc),'retryable':False,'reconcile_required':True}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except BrokerOrderError as exc:
            log.info('Terminal order rejected by broker', extra={'user_id':request.user.id,'account_id':getattr(account,'id',None)})
            return response.Response({'status':'rejected','code':'BROKER_ORDER_REJECTED','detail':str(exc),'retryable':False}, status=status.HTTP_409_CONFLICT)
        except Exception as exc:
            log.exception('Terminal order execution failed', extra={'user_id':request.user.id,'account_id':getattr(account,'id',None)})
            return response.Response({'status':'unknown','code':'EXECUTION_UNAVAILABLE','detail':'Broker execution could not be confirmed. Reconcile the order before retrying.','retryable':False,'reconcile_required':True}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        return response.Response(self.get_serializer(order).data, status=status.HTTP_201_CREATED)
    @decorators.action(detail=False, methods=['post'])
    def preview(self, request):
        try:
            active_account, account_error = self._server_selected_account(request)
            if account_error:
                return account_error
            order_payload = dict(request.data)
            order_payload['broker_account'] = active_account.pk
            serializer = self.get_serializer(data=order_payload); serializer.is_valid(raise_exception=True); data = serializer.validated_data; account = data.get('broker_account')
            if account is None or account.user_id != request.user.id: return response.Response({'status':'rejected','code':'BROKER_ACCOUNT_REQUIRED','detail':'Select a connected broker account.'}, status=status.HTTP_409_CONFLICT)
            if not account.is_connection_eligible: return response.Response({'status':'rejected','code':'BROKER_ACCOUNT_NOT_READY','detail':'The selected broker account is not connected or its credentials are not usable.'}, status=status.HTTP_409_CONFLICT)
            allowed_orders, used_orders, order_limit = check(request.user, 'orders')
            if not allowed_orders:
                plan = effective_plan(request.user)
                return response.Response({'status':'rejected','code':'ORDER_LIMIT_REACHED','detail':f'Your {plan.name} order allowance has been reached for today.','plan':plan.key,'used':used_orders,'limit':order_limit}, status=status.HTTP_429_TOO_MANY_REQUESTS)
            environment = self._environment(account)
            if not environment: return response.Response({'status':'rejected','code':'ACCOUNT_ENVIRONMENT_UNVERIFIED','detail':'Broker account environment has not been verified.'}, status=status.HTTP_409_CONFLICT)
            if environment == 'real' and not bool(getattr(account.broker, 'is_live_trading_supported', False)): return response.Response({'status':'rejected','code':'LIVE_BROKER_UNSUPPORTED','detail':'The selected broker is not live-trading capable.'}, status=status.HTTP_409_CONFLICT)
            if environment == 'real':
                allowed, used, limit = check_live_order(request.user)
                if not allowed: return response.Response({'status':'rejected','code':'LIVE_ORDER_LIMIT_REACHED','detail':f'Your {effective_plan(request.user).name} live-trading allowance has been reached for today.','plan':effective_plan(request.user).key,'used':used,'limit':limit}, status=status.HTTP_429_TOO_MANY_REQUESTS)
                if not bool(getattr(settings, 'ALLOW_LIVE_TRADING', False)): return response.Response({'status':'rejected','code':'LIVE_TRADING_DISABLED','detail':'Live-money trading is disabled by platform configuration.'}, status=status.HTTP_409_CONFLICT)
            symbol = str(data.get('symbol') or '').strip()
            contract_type = str(data.get('contract_type') or '').strip().upper()
            direction = str(data.get('direction') or '').strip().upper()
            if not symbol:
                return response.Response({'status':'rejected','code':'MARKET_SYMBOL_REQUIRED','detail':'Select a broker instrument.'}, status=status.HTTP_400_BAD_REQUEST)
            if not contract_type:
                return response.Response({'status':'rejected','code':'BROKER_CONTRACT_REQUIRED','detail':'Select a broker-supported contract type before previewing.'}, status=status.HTTP_409_CONFLICT)
            duration = data.get('duration') or 60
            duration_unit = str(data.get('duration_unit') or 's').lower().strip()
            try:
                stake_value = Decimal(str(data.get('stake')))
                if not stake_value.is_finite() or stake_value <= 0:
                    raise ValueError('Stake must be greater than zero')
                from types import SimpleNamespace
                from apps.risk.validator import RiskValidator
                RiskValidator().validate_order(SimpleNamespace(
                    user=request.user, broker_account=account, stake=stake_value
                ))
            except Exception as exc:
                log.info('Terminal preview rejected by risk validation', extra={
                    'user_id': request.user.id, 'account_id': account.id,
                    'symbol': symbol, 'reason': str(exc),
                })
                return response.Response({
                    'status':'rejected','code':'PREVIEW_RISK_REJECTED',
                    'detail':str(exc) or 'The stake failed pre-trade risk validation.',
                }, status=status.HTTP_409_CONFLICT)

            # Preview against the selected broker now, rather than treating a
            # persisted snapshot as proof that a live quote is still fresh.
            # This path only reads broker metadata/quotes; it never buys.
            try:
                adapter = BrokerRegistry().adapter(account.broker, account)
                capability_reader = getattr(adapter, 'get_trade_capabilities', None)
                market_reader = getattr(adapter, 'get_market_data', None)
                if not callable(capability_reader) or not callable(market_reader):
                    return response.Response({'status':'rejected','code':'BROKER_PREVIEW_UNSUPPORTED','detail':'The selected broker does not provide the live contract and quote checks required for a safe preview.'}, status=status.HTTP_409_CONFLICT)
                capabilities = _run_in_isolated_context(asyncio.wait_for(capability_reader(symbol), timeout=7.0))
                supported = {
                    str(item.get('contract_type') or '').strip().upper()
                    for item in (capabilities or [])
                    if isinstance(item, dict) and item.get('contract_type')
                }
                if contract_type not in supported:
                    return response.Response({'status':'rejected','code':'BROKER_CONTRACT_UNAVAILABLE','detail':f'The selected broker does not currently offer {contract_type} for {symbol}.'}, status=status.HTTP_409_CONFLICT)
                expected_direction = {
                    'ACCU':'BUY','MULTUP':'BUY','MULTDOWN':'SELL','CALL':'BUY',
                    'PUT':'SELL','RISE':'BUY','FALL':'SELL',
                    'DIGITOVER':'BUY','DIGITUNDER':'SELL','DIGITMATCH':'BUY',
                    'DIGITDIFF':'SELL','DIGITEVEN':'BUY','DIGITODD':'SELL',
                    'NOTOUCH':'SELL','ONETOUCH':'BUY','TURBOSLONG':'BUY',
                    'TURBOSSHORT':'SELL','RUNHIGH':'BUY','RUNLOW':'SELL',
                    'EXPIRYRANGE':'BUY','EXPIRYMISS':'SELL',
                }.get(contract_type)
                if expected_direction and direction != expected_direction:
                    return response.Response({'status':'rejected','code':'BROKER_CONTRACT_DIRECTION_MISMATCH','detail':f'{contract_type} requires {expected_direction}; select the matching direction and preview again.'}, status=status.HTTP_409_CONFLICT)
                quote_data = _run_in_isolated_context(asyncio.wait_for(market_reader(symbol), timeout=7.0))
            except (BrokerAuthenticationError, BrokerConnectionError, BrokerOrderError) as exc:
                return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_UNAVAILABLE','detail':'The selected broker could not verify contract availability and a live quote. No order was submitted.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except (asyncio.TimeoutError, TimeoutError):
                return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_TIMEOUT','detail':'The selected broker quote timed out. No order was submitted; retry only after the live feed recovers.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except Exception:
                log.exception('Authoritative broker preview lookup failed', extra={'user_id':request.user.id,'symbol':symbol,'account_id':account.id})
                return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_UNAVAILABLE','detail':'The selected broker could not verify contract availability and a live quote. No order was submitted.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

            try:
                quote_symbol = str(quote_data.get('symbol') or '').strip()
                price = Decimal(str(quote_data.get('price', quote_data.get('quote'))))
                epoch = int(quote_data.get('epoch'))
                now_epoch = timezone.now().timestamp()
                max_age = max(1, int(getattr(settings, 'BROKER_MARKET_DATA_MAX_AGE_SECONDS', 30)))
                age = now_epoch - epoch
                if quote_symbol != symbol or not price.is_finite() or price <= 0:
                    raise ValueError('Broker quote identity or price is invalid')
                if age < -5 or age > max_age:
                    return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_STALE','detail':f'The broker quote is stale or has an invalid timestamp ({max(0, int(age))}s old; limit {max_age}s). No order was submitted.'}, status=status.HTTP_409_CONFLICT)
                bid_raw, ask_raw = quote_data.get('bid'), quote_data.get('ask')
                bid = Decimal(str(bid_raw)) if bid_raw not in (None, '') else None
                ask = Decimal(str(ask_raw)) if ask_raw not in (None, '') else None
                if (bid is not None and (not bid.is_finite() or bid <= 0)) or (ask is not None and (not ask.is_finite() or ask <= 0)):
                    raise ValueError('Broker bid/ask values are invalid')
                if bid is not None and ask is not None and ask < bid:
                    raise ValueError('Broker ask is below bid')
            except (TypeError, ValueError, InvalidOperation):
                log.warning('Broker returned an invalid live quote during Terminal preview', extra={'user_id':request.user.id,'symbol':symbol,'account_id':account.id})
                return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_INVALID','detail':'The broker returned an invalid or incomplete live quote. No order was submitted.'}, status=status.HTTP_502_BAD_GATEWAY)

            proposal_reader = getattr(adapter, 'get_order_preview', None)
            if not callable(proposal_reader):
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_UNSUPPORTED','detail':'The selected broker cannot provide an authoritative payout estimate for this contract. No order was submitted.'}, status=status.HTTP_409_CONFLICT)
            try:
                proposal = _run_in_isolated_context(asyncio.wait_for(proposal_reader(
                    symbol=symbol,
                    contract_type=contract_type,
                    amount=stake_value,
                    duration=duration,
                    duration_unit=duration_unit,
                ), timeout=7.0))
                if not isinstance(proposal, dict):
                    raise ValueError('Broker proposal response is not an object')
                proposal_cost = Decimal(str(proposal.get('ask_price')))
                payout = Decimal(str(proposal.get('payout')))
                proposal_symbol = str(proposal.get('symbol') or '').strip()
                proposal_contract = str(proposal.get('contract_type') or '').strip().upper()
                proposal_currency = str(proposal.get('currency') or '').upper()
                proposal_duration = int(proposal.get('duration'))
                proposal_duration_unit = str(proposal.get('duration_unit') or '').lower().strip()
                if (not proposal.get('proposal_id') or proposal_symbol != symbol
                        or proposal_contract != contract_type
                        or proposal_currency != str(account.currency or 'USD').upper()
                        or proposal_duration != int(duration) or proposal_duration_unit != duration_unit
                        or not proposal_cost.is_finite() or proposal_cost <= 0
                        or not payout.is_finite() or payout <= 0):
                    raise ValueError('Broker proposal identity or price is invalid')
            except BrokerOrderError as exc:
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_REJECTED','detail':str(exc),'no_order_submitted':True}, status=status.HTTP_409_CONFLICT)
            except (BrokerAuthenticationError, BrokerConnectionError):
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_UNAVAILABLE','detail':'The selected broker could not price this contract. No order was submitted.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except (asyncio.TimeoutError, TimeoutError):
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_TIMEOUT','detail':'The broker payout estimate timed out. No order was submitted.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
            except (TypeError, ValueError, InvalidOperation):
                log.warning('Broker returned an invalid proposal during Terminal preview', extra={'user_id':request.user.id,'symbol':symbol,'account_id':account.id})
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_INVALID','detail':'The broker returned an invalid payout estimate. No order was submitted.'}, status=status.HTTP_502_BAD_GATEWAY)
            except Exception:
                log.exception('Broker proposal lookup failed during Terminal preview', extra={'user_id':request.user.id,'symbol':symbol,'account_id':account.id})
                return response.Response({'status':'rejected','code':'BROKER_PROPOSAL_UNAVAILABLE','detail':'The selected broker could not price this contract. No order was submitted.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

            age = timezone.now().timestamp() - epoch
            if age < -5 or age > max_age:
                return response.Response({'status':'rejected','code':'BROKER_MARKET_DATA_STALE','detail':'The broker quote became stale while the payout estimate was being verified. No order was submitted.'}, status=status.HTTP_409_CONFLICT)
            potential_profit = float(payout - stake_value)
            stake_value = float(stake_value)
            market = {
                'price': float(price),
                'bid': float(bid) if bid is not None else None,
                'ask': float(ask) if ask is not None else None,
                'spread': float(ask - bid) if bid is not None and ask is not None else None,
                'timestamp': datetime.fromtimestamp(epoch, tz=dt_timezone.utc).isoformat(),
                'age_seconds': max(0, int(age)),
                'source': 'selected_broker_live_quote',
            }
            return response.Response({'status':'ready','source':'authoritative_pre_trade_preview','account':{'id':account.id,'broker':account.broker.name,'account_id':account.account_id,'environment':environment,'supports_live':bool(getattr(account.broker,'is_live_trading_supported',False))},'order':{'symbol':symbol,'contract_type':contract_type,'direction':direction.lower(),'order_type':data.get('order_type'),'stake':stake_value,'duration':duration,'duration_unit':duration_unit,'strategy':data.get('strategy','')},'market':market,'estimate':{'proposal_cost':float(proposal_cost),'payout':float(payout),'potential_profit':potential_profit,'currency':str(account.currency or 'USD').upper(),'duration':duration,'duration_unit':duration_unit,'source':'selected_broker_proposal'},'gates':{'account_connected':True,'environment_verified':True,'plan_live_trading':True,'live_trading_allowed':environment != 'real' or bool(getattr(settings,'ALLOW_LIVE_TRADING',False)),'live_order_limit':True,'risk_verified':True,'fresh_market_data':True,'contract_verified':True,'payout_verified':True,'ai_verified':False,'ai_required':False}})
        except Exception:
            log.exception('Pre-trade preview failed', extra={'user_id':request.user.id,'symbol':request.data.get('symbol')})
            return response.Response({'status':'rejected','code':'PREVIEW_INTERNAL_ERROR','detail':'Pre-trade preview could not be completed safely. Check market/broker status and retry.'}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    @decorators.action(detail=True, methods=['post'])
    def cancel(self, request, pk=None):
        try:
            order = ExecutionEngine().cancel_order(self.get_object())
        except OrderValidationError as exc:
            return response.Response({
                'status': 'rejected', 'code': 'ORDER_CANCEL_NOT_SAFE',
                'detail': str(exc), 'retryable': False, 'reconcile_required': True,
            }, status=status.HTTP_409_CONFLICT)
        return response.Response(OrderSerializer(order, context=self.get_serializer_context()).data)

    @decorators.action(detail=True, methods=['post'])
    def retry(self, request, pk=None):
        visible_order = self.get_object()
        with transaction.atomic():
            # Match the queue worker/cancel path lock order to prevent retrying
            # an order while a worker still owns its queue entry.
            queue_entry = ExecutionQueue.objects.select_for_update().filter(order_id=visible_order.pk).first()
            order = Order.objects.select_for_update().get(pk=visible_order.pk)
            if order.status != c.ORDER_STATUS_FAILED:
                return response.Response({
                    'status': 'rejected', 'code': 'EXECUTION_RETRY_FORBIDDEN',
                    'detail': 'Only orders in a confirmed failed state can be retried. Submitted, accepted, executed, cancelled or uncertain orders must not be replayed.',
                    'retryable': False, 'reconcile_required': order.status in {c.ORDER_STATUS_SENT, c.ORDER_STATUS_ACCEPTED, c.ORDER_STATUS_EXECUTED},
                }, status=status.HTTP_409_CONFLICT)
            if queue_entry and queue_entry.status == c.QUEUE_STATUS_PROCESSING:
                return response.Response({
                    'status': 'rejected', 'code': 'EXECUTION_RETRY_IN_PROGRESS',
                    'detail': 'An execution worker still owns this queue entry. Reconcile its result before retrying.',
                    'retryable': False, 'reconcile_required': True,
                }, status=status.HTTP_409_CONFLICT)
            ExecutionEngine().retry(order)
        return response.Response({'status': 'queued'})

class PositionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PositionSerializer
    permission_classes = [permissions.IsAuthenticated, BrokerOnboardingRequired]

    def get_queryset(self):
        account = get_active_account(self.request.user, request=self.request)
        if not account:
            return Position.objects.none()
        return Position.objects.filter(account=account).select_related('broker','account')

    @staticmethod
    def _apply_filters(qs, request):
        symbol = str(request.query_params.get('symbol') or '').strip()
        contract_type = str(request.query_params.get('contract_type') or '').strip()
        direction = str(request.query_params.get('direction') or '').strip()
        status_value = str(request.query_params.get('status') or '').strip()
        currency = str(request.query_params.get('currency') or '').strip().upper()
        query = str(request.query_params.get('q') or request.query_params.get('search') or '').strip()
        if symbol:
            qs = qs.filter(symbol__iexact=symbol)
        if contract_type:
            qs = qs.filter(contract_type__iexact=contract_type)
        if direction:
            qs = qs.filter(direction__iexact=direction)
        if status_value:
            qs = qs.filter(status__iexact=status_value)
        if currency:
            qs = qs.filter(currency__iexact=currency)
        if query:
            qs = qs.filter(Q(symbol__icontains=query) | Q(contract_id__icontains=query) | Q(transaction_id__icontains=query) | Q(contract_type__icontains=query))
        ordering = str(request.query_params.get('ordering') or '-broker_timestamp')
        allowed = {
            'newest':'-broker_timestamp','oldest':'broker_timestamp',
            'pnl':'-profit','-pnl':'profit','stake':'-stake','-stake':'stake',
            'expiry':'expiry_time','-expiry':'-expiry_time',
        }
        ordering = allowed.get(ordering, ordering if ordering in {
            'broker_timestamp','-broker_timestamp','profit','-profit','stake','-stake','expiry_time','-expiry_time'
        } else '-broker_timestamp')
        return qs.order_by(ordering, '-id')

    @decorators.action(detail=False, methods=['get'])
    def open(self, request):
        account = get_active_account(request.user, request=request)
        if not account:
            return response.Response({
                'status':'unavailable',
                'code':'BROKER_ACCOUNT_UNAVAILABLE',
                'detail':'No connected broker account is available for the authenticated user.',
                'data':[],
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            sync_result = _run_in_isolated_context(BrokerPositionSyncService().synchronize(account))
            qs = self._apply_filters(self.get_queryset().filter(status__in=['open','active','pending']), request)
            payload = self.get_serializer(qs, many=True).data
            return response.Response({
                'status':'empty' if not payload else 'ready',
                'source':'broker',
                'data':payload,
                'meta':sync_result['meta'],
            })
        except PositionSyncError as exc:
            if exc.code == 'BROKER_AUTHENTICATION_FAILED':
                return response.Response({
                    'status':'authentication_failure',
                    'code':exc.code,
                    'detail':str(exc),
                    'data':[],
                    'meta':{'account_id':account.pk,'broker_account_id':account.account_id},
                }, status=status.HTTP_401_UNAUTHORIZED)
            qs = self._apply_filters(self.get_queryset().filter(status__in=['open','active','pending']), request)
            payload = self.get_serializer(qs, many=True).data
            if payload:
                return response.Response({
                    'status':'stale',
                    'source':'broker_cache',
                    'detail':str(exc),
                    'data':payload,
                    'meta':{'account_id':account.pk,'broker_account_id':account.account_id,'last_synced_at':account.last_synced_at.isoformat() if account.last_synced_at else None},
                })
            return response.Response({
                'status':'unavailable',
                'code':'BROKER_POSITION_SYNC_FAILED',
                'detail':str(exc),
                'data':[],
                'meta':{'account_id':account.pk,'broker_account_id':account.account_id},
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)

        except Exception as exc:
            log.exception(
                "positions_sync_internal_error",
                extra={"user_id": request.user.id, "account_id": account.id},
            )
            return response.Response({
                'status': 'unavailable',
                'code': 'BROKER_POSITION_SYNC_INTERNAL_ERROR',
                'detail': 'Broker position synchronization failed before authoritative position data could be confirmed.',
                'data': [],
                'meta': {'account_id': account.pk, 'broker_account_id': account.account_id},
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)

    @decorators.action(detail=False, methods=['get'])
    def closed(self, request):
        account = get_active_account(request.user, request=request)
        if not account:
            return response.Response({
                'status':'unavailable',
                'code':'BROKER_ACCOUNT_UNAVAILABLE',
                'detail':'No connected broker account is available for the authenticated user.',
                'data':[],
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        try:
            sync_result = _run_in_isolated_context(BrokerPositionSyncService().synchronize_closed(account))
            qs = self._apply_filters(
                self.get_queryset().filter(status__in=['closed','expired','settled','won','lost']),
                request,
            )
            payload = self.get_serializer(qs, many=True).data
            return response.Response({
                'status':'empty' if not payload else 'ready',
                'source':'broker',
                'data':payload,
                'meta':sync_result['meta'],
            })
        except PositionSyncError as exc:
            if exc.code == 'BROKER_AUTHENTICATION_FAILED':
                return response.Response({
                    'status':'authentication_failure',
                    'code':exc.code,
                    'detail':str(exc),
                    'data':[],
                }, status=status.HTTP_401_UNAUTHORIZED)
            qs = self._apply_filters(
                self.get_queryset().filter(status__in=['closed','expired','settled','won','lost']),
                request,
            )
            payload = self.get_serializer(qs, many=True).data
            if payload:
                return response.Response({
                    'status':'stale',
                    'source':'broker_cache',
                    'detail':str(exc),
                    'data':payload,
                })
            return response.Response({
                'status':'unavailable',
                'code':exc.code,
                'detail':str(exc),
                'data':[],
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        except Exception as exc:
            log.exception(
                "closed_positions_sync_internal_error",
                extra={"user_id": request.user.id, "account_id": account.id},
            )
            return response.Response({
                'status':'unavailable',
                'code':'BROKER_POSITION_SYNC_INTERNAL_ERROR',
                'detail':'Broker closed-position synchronization failed before authoritative data could be confirmed.',
                'data':[],
            }, status=status.HTTP_503_SERVICE_UNAVAILABLE)
class ExecutionLogViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class=ExecutionLogSerializer; permission_classes=[permissions.IsAuthenticated, BrokerOnboardingRequired]
    def get_queryset(self): return ExecutionLog.objects.filter(order__user=self.request.user)
class ReconciliationEventViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class=ReconciliationEventSerializer; permission_classes=[permissions.IsAuthenticated, BrokerOnboardingRequired]
    def get_queryset(self):
        qs=ReconciliationEvent.objects.filter(user=self.request.user).select_related('broker_account','reviewed_by'); status_value=self.request.query_params.get('status'); broker_account=self.request.query_params.get('broker_account')
        if status_value in {ReconciliationEvent.STATUS_OPEN,ReconciliationEvent.STATUS_REVIEWED}: qs=qs.filter(status=status_value)
        if broker_account and broker_account.isdigit(): qs=qs.filter(broker_account_id=int(broker_account))
        return qs
    @decorators.action(detail=True, methods=['post'])
    def review(self, request, pk=None):
        event=self.get_object()
        if event.status == ReconciliationEvent.STATUS_REVIEWED: return response.Response(self.get_serializer(event).data)
        event.mark_reviewed(request.user); return response.Response(self.get_serializer(event).data)


class TradeHistoryPagination(PageNumberPagination):
    page_size = 25
    page_size_query_param = "page_size"
    max_page_size = 100


class TradeHistoryViewSet(viewsets.ReadOnlyModelViewSet):
    """Serve only broker-synchronized history for the authenticated active account."""
    serializer_class = BrokerTradeHistorySerializer
    permission_classes = [permissions.IsAuthenticated, BrokerOnboardingRequired]
    pagination_class = TradeHistoryPagination

    def get_queryset(self):
        account = get_active_account(self.request.user, request=self.request, broker_type="deriv")
        if not account:
            return BrokerTradeHistory.objects.none()
        qs = BrokerTradeHistory.objects.filter(user=self.request.user, broker_account=account)
        query = str(self.request.query_params.get("q") or "").strip()
        symbol = str(self.request.query_params.get("symbol") or "").strip()
        contract_type = str(self.request.query_params.get("contract_type") or "").strip()
        result = str(self.request.query_params.get("status") or "").strip().lower()
        direction = str(self.request.query_params.get("direction") or "").strip().lower()
        if query:
            qs = qs.filter(Q(symbol__icontains=query) | Q(display_name__icontains=query) | Q(contract_type__icontains=query) | Q(broker_contract_id__icontains=query) | Q(broker_transaction_id__icontains=query))
        if symbol:
            qs = qs.filter(symbol__iexact=symbol)
        if contract_type:
            qs = qs.filter(contract_type__iexact=contract_type)
        if result:
            qs = qs.filter(status=result)
        if direction:
            qs = qs.filter(direction__iexact=direction)
        start = self._date_filter("date_from", False)
        end = self._date_filter("date_to", True)
        if start and end and start > end:
            raise ValidationError({"date_range": "date_from must not be later than date_to."})
        if start:
            qs = qs.filter(broker_timestamp__gte=start)
        if end:
            qs = qs.filter(broker_timestamp__lte=end)
        return qs

    def _date_filter(self, name, end_of_day):
        value = self.request.query_params.get(name)
        if not value:
            return None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt_timezone.utc)
            return parsed.replace(hour=23, minute=59, second=59, microsecond=999999) if end_of_day else parsed.replace(hour=0, minute=0, second=0, microsecond=0)
        except ValueError as exc:
            raise ValidationError({name: f"Invalid {name} value."}) from exc

    def get_serializer_context(self):
        context = super().get_serializer_context()
        account = get_active_account(self.request.user, request=self.request, broker_type="deriv")
        ids = list(self.get_queryset().values_list("broker_contract_id", flat=True)) if account else []
        context["ai_by_contract"] = {
            order.broker_reference: {"context": order.validation_context or {}, "created_at": order.created_at}
            for order in Order.objects.filter(
                user=self.request.user,
                broker_account=account,
                broker_reference__in=[x for x in ids if x],
            ).only("broker_reference", "validation_context", "created_at")
        } if account else {}
        return context

    def list(self, request, *args, **kwargs):
        account = get_active_account(request.user, request=request, broker_type="deriv")
        if not account:
            return response.Response(
                {"state": "unavailable", "code": "NO_ACTIVE_DERIV_ACCOUNT", "detail": "No connected Deriv account is available for Trade History."},
                status=status.HTTP_409_CONFLICT,
            )

        sync_state = "cached"
        sync_error = None
        if str(request.query_params.get("refresh", "1")).lower() not in {"0", "false", "no"}:
            try:
                date_from = request.query_params.get("date_from")
                date_to = request.query_params.get("date_to")

                def epoch(value, end=False):
                    if not value:
                        return None
                    try:
                        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
                    except ValueError as exc:
                        field = "date_to" if end else "date_from"
                        raise ValueError(f"Invalid {field} value.") from exc
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=dt_timezone.utc)
                    if end:
                        parsed = parsed.replace(hour=23, minute=59, second=59, microsecond=999999)
                    return int(parsed.timestamp())

                try:
                    from_epoch = epoch(date_from)
                    to_epoch = epoch(date_to, True)
                except ValueError as exc:
                    return response.Response(
                        {"state": "invalid_request", "code": "INVALID_DATE_RANGE", "detail": str(exc)},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                if from_epoch is not None and to_epoch is not None and from_epoch > to_epoch:
                    return response.Response(
                        {"state": "invalid_request", "code": "INVALID_DATE_RANGE", "detail": "date_from must not be later than date_to."},
                        status=status.HTTP_400_BAD_REQUEST,
                    )

                result = _run_in_isolated_context(
                    DerivTradeHistoryService(account).sync(
                        limit=100, date_from=from_epoch, date_to=to_epoch
                    )
                )
                sync_state = result["state"]
            except BrokerAuthenticationError as exc:
                sync_error = {"code": "BROKER_AUTHENTICATION_FAILED", "detail": str(exc), "retryable": False}
                sync_state = "auth_failed"
            except BrokerConnectionError as exc:
                sync_error = {"code": "BROKER_UNAVAILABLE", "detail": str(exc), "retryable": True}
                sync_state = "unavailable"
            except BrokerOrderError as exc:
                sync_error = {"code": "BROKER_HISTORY_REJECTED", "detail": str(exc), "retryable": False}
                sync_state = "unavailable"
            except TradeHistorySyncError as exc:
                sync_error = {"code": exc.code, "detail": str(exc), "retryable": bool(exc.retryable)}
                sync_state = "unavailable"
            except Exception as exc:
                log.exception(
                    "trade_history_sync_failed",
                    extra={
                        "user_id": request.user.id,
                        "account_id": account.id,
                        "exception_type": type(exc).__name__,
                    },
                )
                sync_error = {
                    "code": "TRADE_HISTORY_SYNC_INTERNAL_ERROR",
                    "detail": "Trade History synchronization failed before broker data could be confirmed.",
                    "retryable": True,
                }
                sync_state = "unavailable"

        qs = self.filter_queryset(self.get_queryset())
        paginator = self.paginator
        if paginator is not None:
            page = paginator.paginate_queryset(qs, request, view=self)
            data = self.get_serializer(page, many=True).data
            cached_exists = BrokerTradeHistory.objects.filter(user=request.user, broker_account=account).exists()
            if sync_state == "auth_failed" and not cached_exists:
                return response.Response({"state": "authentication_failed", "error": sync_error}, status=status.HTTP_401_UNAUTHORIZED)
            if sync_state == "unavailable" and not cached_exists:
                return response.Response(
                    {"state": "unavailable", "error": sync_error},
                    status=status.HTTP_503_SERVICE_UNAVAILABLE,
                )
            payload = paginator.get_paginated_response(data).data
            payload["state"] = "empty" if not data and sync_state == "cached" else ("cached" if sync_state == "cached" else sync_state)
            payload["account"] = {
                "id": account.id,
                "broker_account_id": account.account_id,
                "currency": account.currency,
                "last_synced_at": account.last_synced_at,
            }
            if sync_error:
                payload["error"] = sync_error
                payload["state"] = "stale"
            return response.Response(payload)
        data = self.get_serializer(qs, many=True).data
        return response.Response({"state": "empty" if not data else sync_state, "count": len(data), "results": data, "error": sync_error})
