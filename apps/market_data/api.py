import asyncio
from django.core.cache import cache
from rest_framework.decorators import api_view, permission_classes
from apps.core.permissions import BrokerOnboardingRequired
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.shortcuts import get_object_or_404
from .models import Tick, Candle, MarketSnapshot, MarketStatistics
from .serializers import MarketSymbolSerializer, TickSerializer, CandleSerializer, MarketSnapshotSerializer, MarketStatisticsSerializer
from .deriv_sync import fetch_tick, sync_active_symbols
from .services import MarketDataService
from .historical import persist_broker_chart_history, persist_broker_tick_history
from . import broker_native
from .constants import TIMEFRAMES
from apps.brokers.services import BrokerRegistry
from apps.brokers.exceptions import BrokerConnectionError, BrokerAuthenticationError, BrokerOrderError
from apps.core.account_context import get_active_account


def _limit(request, default=500, maximum=1000):
    try:
        raw = request.query_params.get("limit", request.query_params.get("page_size", default))
        return max(1, min(int(raw), maximum))
    except (TypeError, ValueError): return default


def _connected_account(user, request=None):
    return get_active_account(user, request=request)


def _last_known_tick(symbol):
    return Tick.objects.select_related("symbol").filter(symbol__symbol=symbol).order_by("-epoch", "-received_at").first()


def _stale_tick_response(tick, account):
    payload = TickSerializer(tick).data
    payload.update({"broker": account.broker.name, "account_id": account.account_id, "stale": True, "source": "last_known_broker_quote"})
    return Response(payload, status=status.HTTP_200_OK)


async def _bounded_market_data(adapter, symbol, timeout=7.0):
    return await asyncio.wait_for(adapter.get_market_data(symbol), timeout=timeout)


@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def markets(request):
    account = _connected_account(request.user, request=request)
    if not account:
        return Response({"detail": "Connect a broker before loading markets."}, status=status.HTTP_409_CONFLICT)
    values = (
        MarketDataService.symbols.catalogue(
            broker=account.broker.broker_type, active=True, tradable=True
        )
        .values_list("market", flat=True)
        .distinct()
        .order_by("market")
    )
    return Response({
        "status": "ok",
        "broker": account.broker.name,
        "account_id": account.account_id,
        "markets": list(values),
    })

@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def symbols(request):
    account = _connected_account(request.user, request=request)
    if not account:
        return Response({"detail": "Connect a broker before loading its market universe."}, status=status.HTTP_409_CONFLICT)
    queryset = MarketDataService.symbols.catalogue(
        broker=account.broker.broker_type, active=True, tradable=True
    )
    data = MarketSymbolSerializer(queryset[:_limit(request, default=100, maximum=500)], many=True).data
    return Response({
        "status": "ok",
        "broker": account.broker.name,
        "account_id": account.account_id,
        "source": "broker_market_catalogue",
        "symbols": data,
        "count": len(data),
    })

@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_catalogue(request):
    """Compatibility alias for the canonical broker-native catalogue."""
    return broker_native.catalogue(request)

@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def symbol_detail(request, symbol):
    account = _connected_account(request.user, request=request)
    if not account:
        return Response({"detail": "Connect a broker before loading symbol details."}, status=status.HTTP_409_CONFLICT)
    row = get_object_or_404(
        MarketDataService.symbols.catalogue(
            broker=account.broker.broker_type, active=True, tradable=None
        ),
        symbol=symbol,
    )
    return Response(MarketSymbolSerializer(row).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def latest_tick(request):
    qs = Tick.objects.select_related("symbol")
    if request.query_params.get("symbol"): qs = qs.filter(symbol__symbol=request.query_params["symbol"])
    tick = qs.order_by("-epoch").first(); return Response(TickSerializer(tick).data if tick else {})

@api_view(["GET"])
@permission_classes([AllowAny])
def tick_history(request):
    qs = Tick.objects.select_related("symbol").order_by("-epoch")
    if request.query_params.get("symbol"): qs = qs.filter(symbol__symbol=request.query_params["symbol"])
    return Response(TickSerializer(qs[:_limit(request)], many=True).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def candles(request): return Response(CandleSerializer(Candle.objects.select_related("symbol").order_by("-epoch")[:_limit(request)], many=True).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def candle_history(request):
    qs = Candle.objects.select_related("symbol").order_by("-epoch")
    if request.query_params.get("symbol"): qs = qs.filter(symbol__symbol=request.query_params["symbol"])
    if request.query_params.get("timeframe"): qs = qs.filter(timeframe=request.query_params["timeframe"])
    return Response(CandleSerializer(qs[:_limit(request)], many=True).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def statistics(request): return Response(MarketStatisticsSerializer(MarketStatistics.objects.all()[:100], many=True).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def snapshot(request):
    qs = MarketSnapshot.objects.select_related("symbol").order_by("-timestamp")
    if request.query_params.get("symbol"): qs = qs.filter(symbol__symbol=request.query_params["symbol"])
    return Response(MarketSnapshotSerializer(qs[:_limit(request, default=100, maximum=500)], many=True).data)

@api_view(["POST"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def sync_symbols(request):
    account = _connected_account(request.user, request=request)
    if not account: return Response({"status":"error","code":"NO_CONNECTED_BROKER","detail":"Connect a broker before synchronizing its market universe."}, status=status.HTTP_409_CONFLICT)
    if account.broker.broker_type != "deriv": return Response({"status":"error","code":"BROKER_MARKET_SYNC_UNSUPPORTED","detail":f"Market synchronization is not implemented for {account.broker.name} yet."}, status=status.HTTP_409_CONFLICT)
    try:
        count = sync_active_symbols(); return Response({"status":"ok","symbols":count,"broker":account.broker.name,"account_id":account.account_id,"source":"deriv_active_symbols","stale":False})
    except Exception:
        cached_count = MarketDataService.symbols.catalogue(broker="deriv", active=True, tradable=None).count()
        if cached_count: return Response({"status":"stale","symbols":cached_count,"broker":account.broker.name,"account_id":account.account_id,"source":"cached_deriv_active_symbols","stale":True,"detail":"Live broker market catalogue refresh is temporarily unavailable; serving the last known broker catalogue."})
        return Response({"status":"error","code":"BROKER_MARKET_SYNC_FAILED","detail":"Live broker market catalogue is temporarily unavailable and no cached catalogue exists."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_tick(request):
    symbol = str((request.data.get("symbol") if request.method == "POST" else request.query_params.get("symbol")) or "").strip()
    if not symbol: return Response({"detail":"symbol is required"}, status=status.HTTP_400_BAD_REQUEST)
    account = _connected_account(request.user, request=request)
    if not account: return Response({"detail":"Connect a broker before requesting live broker quotes."}, status=status.HTTP_409_CONFLICT)
    if not MarketDataService.symbols.catalogue(
        broker=account.broker.broker_type, active=True, tradable=None, symbol=symbol
    ).exists(): return Response({"detail":"The requested symbol is not in the current broker market catalogue."}, status=status.HTTP_404_NOT_FOUND)
    try:
        if account.broker.broker_type == "deriv": data = fetch_tick(symbol)
        else: data = asyncio.run(_bounded_market_data(BrokerRegistry().adapter(account.broker, account), symbol))
        tick = MarketDataService().tick_service.ingest({"symbol": symbol, "quote": data.get("price", data.get("quote")), "bid": data.get("bid"), "ask": data.get("ask"), "epoch": data.get("epoch"), "volume": data.get("volume", 0)})
        payload = TickSerializer(tick).data; payload.update({"broker":account.broker.name,"account_id":account.account_id,"stale":False,"source":"live_broker_quote"}); return Response(payload)
    except BrokerAuthenticationError as exc:
        cached = _last_known_tick(symbol); return _stale_tick_response(cached, account) if cached else Response({"status":"error","code":"BROKER_AUTHENTICATION_FAILED","detail":str(exc)}, status=status.HTTP_401_UNAUTHORIZED)
    except (BrokerConnectionError, BrokerOrderError, RuntimeError, asyncio.TimeoutError) as exc:
        cached = _last_known_tick(symbol); return _stale_tick_response(cached, account) if cached else Response({"status":"error","code":"BROKER_TICK_FAILED","detail":str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception:
        cached = _last_known_tick(symbol); return _stale_tick_response(cached, account) if cached else Response({"status":"error","code":"BROKER_TICK_FAILED","detail":"Broker market data request failed."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)

@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_chart_capabilities(request):
    account = _connected_account(request.user, request=request)
    if not account: return Response({"detail":"Connect a broker before loading chart capabilities."}, status=status.HTTP_409_CONFLICT)
    try:
        adapter = BrokerRegistry().adapter(account.broker, account)
        if not hasattr(adapter, "get_chart_capabilities"):
            return Response({"status":"error","code":"BROKER_CHART_CAPABILITIES_UNSUPPORTED","detail":"The connected broker adapter does not publish chart capabilities."}, status=status.HTTP_409_CONFLICT)
        payload = awaitable_to_sync(adapter.get_chart_capabilities())
        if not isinstance(payload, dict) or not payload.get("timeframes"):
            return Response({"status":"error","code":"BROKER_CHART_CAPABILITIES_INVALID","detail":"The broker returned no usable chart capabilities."}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
        payload.update({"broker": account.broker.name, "account_id": account.account_id, "source": "broker_adapter_capabilities"})
        return Response(payload)
    except Exception as exc:
        return Response({"status":"error","code":"BROKER_CHART_CAPABILITIES_FAILED","detail":str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


def awaitable_to_sync(awaitable): return asyncio.run(asyncio.wait_for(awaitable, timeout=7.0))

@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_chart_history(request):
    symbol = str(request.query_params.get("symbol") or "").strip()
    mode = str(request.query_params.get("mode") or "ticks").lower().strip()
    granularity = request.query_params.get("granularity")
    if not symbol: return Response({"detail":"symbol is required"}, status=status.HTTP_400_BAD_REQUEST)
    if mode not in {"ticks", "candles"}: return Response({"detail":"mode must be ticks or candles"}, status=status.HTTP_400_BAD_REQUEST)
    account = _connected_account(request.user, request=request)
    if not account: return Response({"detail":"Connect a broker before loading live chart history."}, status=status.HTTP_409_CONFLICT)
    broker_code = str(getattr(account.broker, "broker_type", "") or account.broker.name).strip().lower()
    market_symbol = MarketDataService.symbols.catalogue(
        broker=broker_code, active=True, tradable=True, symbol=symbol
    ).first()
    if not market_symbol: return Response({"detail":"This instrument is not available or tradable through your selected broker account. Choose an instrument from that broker catalogue."}, status=status.HTTP_404_NOT_FOUND)
    try:
        adapter = BrokerRegistry().adapter(account.broker, account)
        if not hasattr(adapter, "get_chart_history"): return Response({"status":"error","code":"BROKER_CHART_HISTORY_UNSUPPORTED","detail":"The connected broker adapter does not expose chart history."}, status=status.HTTP_409_CONFLICT)
        data = awaitable_to_sync(adapter.get_chart_history(symbol, mode=mode, count=_limit(request, 500, 1000), granularity=granularity))
        if not isinstance(data, dict) or data.get("symbol") != symbol or not isinstance(data.get("items"), list):
            return Response({"status":"error","code":"BROKER_CHART_HISTORY_INVALID","detail":"The broker returned an invalid chart history payload."}, status=status.HTTP_502_BAD_GATEWAY)

        persistence = None
        if mode == "candles":
            try:
                granularity_seconds = int(granularity)
                timeframe = next((name for name, seconds in TIMEFRAMES.items() if seconds == granularity_seconds and name != "tick"), None)
                if timeframe:
                    persistence = persist_broker_chart_history(symbol, timeframe, data["items"])
                else:
                    persistence = {"status": "not_persisted", "reason": "unsupported_granularity"}
            except (TypeError, ValueError):
                persistence = {"status": "not_persisted", "reason": "invalid_granularity"}
        else:
            persistence = persist_broker_tick_history(symbol, data["items"])

        data.update({"broker": account.broker.name, "account_id": account.account_id, "source": "live_broker", "persistence": persistence})
        return Response(data)
    except (BrokerAuthenticationError, BrokerConnectionError, BrokerOrderError, asyncio.TimeoutError) as exc:
        cached = _last_known_tick(symbol)
        if cached: return _stale_tick_response(cached, account)
        return Response({"status":"error","code":"BROKER_CHART_HISTORY_FAILED","detail":str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
    except Exception as exc:
        return Response({"status":"error","code":"BROKER_CHART_HISTORY_FAILED","detail":str(exc)}, status=status.HTTP_503_SERVICE_UNAVAILABLE)
