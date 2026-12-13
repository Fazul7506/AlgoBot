from collections import Counter
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone
from django.db.models import Q
from rest_framework.decorators import api_view, permission_classes
from apps.core.permissions import BrokerOnboardingRequired
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response

from .services import MarketDataService
from apps.brokers.models import Order, Position
from apps.strategies.models import StrategySignal
from apps.core.account_context import get_active_account

SNAPSHOT_FRESHNESS_SECONDS = 30
SIGNAL_ACTIVE_SECONDS = 300


def _limit(request, default=50, maximum=100):
    try:
        return max(1, min(int(request.query_params.get("limit", default)), maximum))
    except (TypeError, ValueError):
        return default


def _fresh(snapshot, now):
    if snapshot is None:
        return False, None
    age = max(0, int((now - snapshot.timestamp).total_seconds()))
    return age <= SNAPSHOT_FRESHNESS_SECONDS, age


def _signal_direction(signal):
    return str(getattr(signal, "signal", "") or "").upper()


def _signal_confluence(signals):
    directions = Counter(_signal_direction(s) for s in signals if _signal_direction(s) in {"BUY", "SELL"})
    if not directions:
        return None, 0, 0, 0.0, []
    dominant, dominant_count = directions.most_common(1)[0]
    opposing = directions.get("SELL" if dominant == "BUY" else "BUY", 0)
    total = dominant_count + opposing
    agreement = dominant_count / total if total else 0.0
    confidences = [max(0.0, min(1.0, float(s.confidence or 0) / 100.0)) for s in signals if _signal_direction(s) in {"BUY", "SELL"}]
    confidence = sum(confidences) / len(confidences) if confidences else 0.0
    timeframes = sorted({str(getattr(s.configuration, "timeframe", "")).strip() for s in signals if getattr(s, "configuration", None) and str(getattr(s.configuration, "timeframe", "")).strip()})
    return dominant, dominant_count, opposing, agreement * confidence, timeframes


@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def market_intelligence(request):
    """Return broker-backed market intelligence without fabricating observations."""
    symbol_filter = str(request.query_params.get("symbol") or "").strip()
    fresh_only = str(request.query_params.get("fresh_only") or "").lower() in {"1", "true", "yes"}
    now = timezone.now()
    account = get_active_account(request.user, request=request)
    symbols = MarketDataService.symbols.catalogue(
        broker=account.broker.broker_type if account else None,
        active=True,
        tradable=True,
        symbol=symbol_filter or None,
    ).select_related("snapshot")
    symbol_values = list(symbols.values_list("symbol", flat=True))
    signals = StrategySignal.objects.filter(
        configuration__user=request.user,
        configuration__broker_account=account,
        symbol__in=symbol_values,
        timestamp__lte=now,
    ).select_related("strategy", "configuration").order_by("-timestamp") if account else StrategySignal.objects.none()
    signals_by_symbol = {}
    for signal in signals:
        signals_by_symbol.setdefault(signal.symbol, []).append(signal)
    results = []
    for market in symbols[:_limit(request)]:
        snapshot = getattr(market, "snapshot", None)
        is_fresh, freshness_seconds = _fresh(snapshot, now)
        if fresh_only and not is_fresh:
            continue
        recent = signals_by_symbol.get(market.symbol, [])[:12]
        dominant, buy_count, sell_count, signal_strength, timeframes = _signal_confluence(recent)
        evidence = []
        price_score = Decimal("0")
        if snapshot is not None:
            change = Decimal(str(snapshot.change_percent or 0))
            if change > 0:
                price_score += Decimal("1")
                evidence.append("positive_price_change")
            elif change < 0:
                price_score -= Decimal("1")
                evidence.append("negative_price_change")
            evidence.append("broker_spread_observed")
            evidence.append("fresh_broker_snapshot" if is_fresh else "stale_broker_snapshot")
        if dominant:
            evidence.append(f"signal_confluence_{dominant.lower()}")
        direction_score = Decimal(str(signal_strength))
        if dominant == "SELL":
            direction_score *= -1
        combined_score = price_score + direction_score
        results.append({
            "symbol": market.symbol,
            "display_name": market.display_name,
            "market": market.market,
            "sub_market": market.sub_market,
            "tradable": bool(market.is_tradable),
            "status": "ready" if is_fresh else ("stale" if snapshot is not None else "no_data"),
            "fresh": is_fresh,
            "freshness_seconds": freshness_seconds,
            "confluence_score": round(float(combined_score), 6),
            "signal_strength": round(float(signal_strength), 6),
            "dominant_direction": dominant,
            "signal_count": len(recent),
            "buy_signals": buy_count,
            "sell_signals": sell_count,
            "timeframes": timeframes,
            "evidence": evidence,
            "snapshot_timestamp": snapshot.timestamp.isoformat() if snapshot else None,
            "source": "broker_snapshot_store_and_strategy_signals",
        })
    results.sort(key=lambda row: row["confluence_score"], reverse=True)
    return Response({
        "status": "ok",
        "source": "backend_market_intelligence",
        "freshness_policy_seconds": SNAPSHOT_FRESHNESS_SECONDS,
        "count": len(results),
        "results": results,
    })


@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def signal_lifecycle(request):
    """Return account-scoped signal lifecycle records with bounded server-side pagination."""
    symbol = str(request.query_params.get("symbol") or "").strip()
    market = str(request.query_params.get("market") or "").strip().lower()
    category = str(request.query_params.get("category") or "all").strip().lower()
    now = timezone.now()
    try:
        page = max(1, int(request.query_params.get("page", "1")))
        page_size = max(1, min(int(request.query_params.get("page_size", request.query_params.get("limit", "10"))), 100))
    except (TypeError, ValueError):
        return Response({"detail": "page and page_size must be integers."}, status=400)
    if category not in {"all", "high", "scalping", "intraday", "swing"}:
        return Response({"detail": "Unsupported signal category."}, status=400)

    account = get_active_account(request.user, request=request)
    qs = (StrategySignal.objects.select_related("strategy", "configuration")
          .filter(configuration__user=request.user, configuration__broker_account=account, timestamp__lte=now)
          .order_by("-timestamp", "-id")) if account else StrategySignal.objects.none()
    if symbol:
        qs = qs.filter(symbol=symbol)
    if market:
        # Market classifications come from the canonical active market registry,
        # never from ticker-prefix guesses in the browser.
        market_symbols = MarketDataService.symbols.catalogue(
            active=True, tradable=None, market=market
        ).values_list("symbol", flat=True)
        qs = qs.filter(symbol__in=market_symbols)
    filtered_qs = qs
    category_counts = {
        "all": filtered_qs.count(),
        "high": filtered_qs.filter(confidence__gte=70).count(),
        "scalping": filtered_qs.filter(Q(strategy__name__icontains="scalp") | Q(configuration__timeframe__in=["M1", "M5"])).count(),
        "swing": filtered_qs.filter(Q(strategy__name__icontains="swing") | Q(configuration__timeframe__in=["H4", "D1"])).count(),
        "intraday": filtered_qs.filter(Q(strategy__name__icontains="intraday") | Q(configuration__timeframe__in=["M15", "M30", "H1"])).count(),
    }
    if category == "high":
        qs = qs.filter(confidence__gte=70)
    elif category == "scalping":
        qs = qs.filter(Q(strategy__name__icontains="scalp") | Q(configuration__timeframe__in=["M1", "M5"]))
    elif category == "swing":
        qs = qs.filter(Q(strategy__name__icontains="swing") | Q(configuration__timeframe__in=["H4", "D1"]))
    elif category == "intraday":
        qs = qs.filter(Q(strategy__name__icontains="intraday") | Q(configuration__timeframe__in=["M15", "M30", "H1"]))

    asset_qs = (StrategySignal.objects.filter(configuration__user=request.user, configuration__broker_account=account, timestamp__lte=now) if account else StrategySignal.objects.none())
    if market:
        asset_qs = asset_qs.filter(symbol__in=market_symbols)
    total = qs.count()
    start = (page - 1) * page_size
    records = list(qs[start:start + page_size])
    registry_markets = dict(
        MarketDataService.symbols.catalogue(
            active=True, tradable=None
        ).filter(symbol__in={row.symbol for row in records}).values_list("symbol", "market")
    )
    data = []
    for signal in records:
        age_seconds = max(0, int((now - signal.timestamp).total_seconds()))
        lifecycle = "active" if age_seconds <= SIGNAL_ACTIVE_SECONDS else "expired"
        order = Order.objects.filter(
            Q(routing_context__signal_id=str(signal.id)) | Q(routing_context__signal_id=signal.id),
            user=request.user,
            account=account,
            symbol=signal.symbol,
        ).order_by("-created_at").first() if account else None
        position = None
        if order is not None and order.broker_order_id:
            position = Position.objects.filter(
                account=account, broker_order_id=order.broker_order_id,
            ).order_by("-broker_timestamp", "-id").first()
        execution_state = "not_executed"
        if order is not None:
            execution_state = "executed" if order.status in {"filled", "executed", "completed", "reconciled"} else str(order.status or "pending")
        settlement_state = None
        if position is not None:
            settlement_state = "settled" if position.settlement_time or position.closed_at else "open"
        metadata = signal.metadata if isinstance(signal.metadata, dict) else {}
        data.append({
            "id": signal.id,
            "symbol": signal.symbol,
            "direction": _signal_direction(signal) or None,
            "confidence": signal.confidence,
            "strategy": signal.strategy.name,
            "strategy_category": getattr(signal.strategy, "category", None),
            "timeframe": signal.configuration.timeframe if signal.configuration else "",
            "market_type": registry_markets.get(signal.symbol) or metadata.get("market_type") or metadata.get("market") or metadata.get("asset_class"),
            "market_regime": metadata.get("market_regime"),
            "entry_price": signal.entry_price,
            "take_profit": signal.take_profit,
            "stop_loss": signal.stop_loss,
            "created_at": signal.timestamp.isoformat(),
            "age_seconds": age_seconds,
            "lifecycle": lifecycle,
            "execution_state": execution_state,
            "settlement_state": settlement_state,
            "order_id": order.id if order else None,
            "broker_order_id": order.broker_order_id if order else None,
            "contract_id": position.contract_id if position else None,
            "transaction_id": position.transaction_id if position else None,
        })
    return Response({
        "status": "ok",
        "source": "persisted_strategy_signals",
        "active_window_seconds": SIGNAL_ACTIVE_SECONDS,
        "count": total,
        "total": total,
        "page": page,
        "page_size": page_size,
        "pages": (total + page_size - 1) // page_size,
        "category_counts": category_counts,
        "active_count": filtered_qs.filter(timestamp__gte=now - timedelta(seconds=SIGNAL_ACTIVE_SECONDS)).count(),
        "asset_options": list(asset_qs.values_list("symbol", flat=True).distinct().order_by("symbol")),
        "signals": data,
    })
