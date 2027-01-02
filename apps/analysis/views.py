from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import time
import threading
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal, InvalidOperation

from django.core.cache import cache
from django.http import JsonResponse
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from apps.analysis.advanced import analyze_candles
from apps.analysis.broker_intelligence import build_account_risk_context
from apps.brokers.services import BrokerRegistry, SynchronizationService
from apps.core.account_context import get_active_account
from apps.market_data.models import MarketSnapshot, MarketSymbol
from apps.market_data.services import MarketDataService
from apps.strategies.models import StrategySignal
from apps.market_data.deriv_sync import fetch_contracts_for, fetch_tick, sync_active_symbols
from apps.market_data.historical import persist_broker_chart_history, persist_broker_tick_history
from apps.market_data.constants import TIMEFRAMES
from apps.market_data.research_data import ResearchDataService
from apps.ai_engine.services import PredictionService, RecommendationService
from apps.core.permissions import BrokerOnboardingRequired


ANALYSIS_MARKETS_CACHE_SECONDS = 60
ANALYSIS_CACHE_SECONDS = 15
ANALYSIS_CONTRACT_TIMEOUT_SECONDS = 2.5
_ANALYSIS_CONTRACT_EXECUTOR = ThreadPoolExecutor(max_workers=4, thread_name_prefix="analysis-contracts")
_ANALYSIS_MARKET_SYNC_EXECUTOR = ThreadPoolExecutor(max_workers=1, thread_name_prefix="analysis-market-sync")
_ANALYSIS_MARKET_SYNC_LOCK = threading.Lock()
_analysis_market_sync_future = None
STRATEGY_BASELINE_MAX_AGE_SECONDS = 300

logger = logging.getLogger(__name__)


_analysis_cache_unavailable_until = 0.0
_ANALYSIS_CACHE_FAILURE_COOLDOWN_SECONDS = 30.0


def _as_items(value):
    """Normalize broker/API fields that may be scalar or collection-shaped."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set, frozenset)):
        return list(value)
    return [value]


def _safe_cache_get(key, default=None):
    """Cache reads must never take the Analysis API down when the shared cache is unavailable."""
    global _analysis_cache_unavailable_until
    now = time.monotonic()
    if now < _analysis_cache_unavailable_until:
        return default
    try:
        value = cache.get(key, default)
        _analysis_cache_unavailable_until = 0.0
        return value
    except Exception as exc:
        if now >= _analysis_cache_unavailable_until:
            logger.warning("analysis_cache_unavailable", extra={"cache_key": key, "error": str(exc)[:180]})
        _analysis_cache_unavailable_until = now + _ANALYSIS_CACHE_FAILURE_COOLDOWN_SECONDS
        return default


def _safe_cache_set(key, value, timeout):
    """Best-effort cache write; the database/broker remains the source of truth."""
    global _analysis_cache_unavailable_until
    now = time.monotonic()
    if now < _analysis_cache_unavailable_until:
        return False
    try:
        cache.set(key, value, timeout)
        _analysis_cache_unavailable_until = 0.0
        return True
    except Exception as exc:
        logger.warning("analysis_cache_unavailable", extra={"cache_key": key, "error": str(exc)[:180]})
        _analysis_cache_unavailable_until = now + _ANALYSIS_CACHE_FAILURE_COOLDOWN_SECONDS
        return False


def _latest_strategy_baseline(request, account, symbol, timeframe):
    """Read the latest persisted strategy result for the active broker account.

    This is observation-only: it never runs a strategy or triggers execution.
    """
    account_id = getattr(account, "pk", None)
    if account is None or account_id is None:
        return None
    return (
        StrategySignal.objects.select_related("strategy", "configuration")
        .filter(
            configuration__user=request.user,
            configuration__broker_account_id=account_id,
            configuration__symbol=symbol,
            configuration__timeframe=timeframe,
            configuration__is_active=True,
            configuration__enabled=True,
            strategy__enabled=True,
            timestamp__lte=timezone.now(),
        )
        .order_by("-timestamp")
        .first()
    )



def _authenticated_contract_capabilities(account, symbol):
    """Fetch broker contract capabilities through the selected account session.

    Contract availability is account/broker scoped. Never expose or persist the
    OAuth token; only broker-published capability metadata is returned.
    """
    adapter = BrokerRegistry().adapter(account.broker, account)
    available = asyncio.run(adapter.get_trade_capabilities(symbol))
    if not isinstance(available, list):
        raise RuntimeError("Deriv returned an invalid contract capability payload")
    contracts = [item for item in available if isinstance(item, dict) and item.get("contract_type")]
    return {
        "symbol": symbol,
        "source": "deriv_authenticated_contracts_for",
        "available": contracts,
        "available_contract_types": sorted({str(item.get("contract_type")) for item in contracts if item.get("contract_type")}),
        "available_contract_families": sorted({str(item.get("contract_category")) for item in contracts if item.get("contract_category")}),
        "market_types": sorted({str(item.get("market")) for item in contracts if item.get("market")}),
        "submarkets": sorted({str(item.get("submarket")) for item in contracts if item.get("submarket")}),
        "expiry_types": sorted({str(item.get("expiry_type")) for item in contracts if item.get("expiry_type")}),
        "sentiments": sorted({str(item.get("sentiment")) for item in contracts if item.get("sentiment")}),
        "barriers": sorted({str(value) for item in contracts for value in _as_items(item.get("barriers")) if value not in (None, "")}),
        "fetched_at": int(time.time()),
    }


def _select_validated_contract(capabilities, direction=None, timeframe=None):
    """Select one broker-published contract for research display.

    This is a broker-capability selection, not a claim of profitability or
    seasonal superiority. Only an entry returned by Deriv's contracts_for
    response can be selected. Direction and timeframe are used as observable
    research context; no seasonal assumption is invented.
    """
    if not isinstance(capabilities, dict):
        return None
    available = capabilities.get("available") or []
    if not isinstance(available, list):
        return None
    direction = str(direction or "").upper()
    if direction not in {"BUY", "SELL"}:
        return None
    preferred_sentiment = "up" if direction == "BUY" else "down"
    timeframe = str(timeframe or "").upper()

    directional_types = {
        "BUY": {"CALL", "RISE", "HIGHER", "UPORDOWN", "MULTUP", "TURBOSLONG", "VANILLALONGCALL"},
        "SELL": {"PUT", "FALL", "LOWER", "UPORDOWN", "MULTDOWN", "TURBOSSHORT", "VANILLALONGPUT"},
    }

    def score(item):
        contract_type = str(item.get("contract_type") or "").upper()
        sentiment = str(item.get("sentiment") or "").lower()
        expiry = str(item.get("expiry_type") or "").lower()
        value = 0
        if preferred_sentiment and sentiment == preferred_sentiment:
            value += 100
        if direction and contract_type in directional_types.get(direction, set()):
            value += 50
        if timeframe in {"M1", "M5", "M15", "M30", "H1", "H4"} and expiry == "intraday":
            value += 10
        if timeframe == "D1" and expiry == "daily":
            value += 10
        return value

    candidates = [
        item for item in available
        if isinstance(item, dict)
        and item.get("contract_type")
        and item.get("contract_category")
        and (not preferred_sentiment or str(item.get("sentiment") or "").lower() == preferred_sentiment or str(item.get("contract_type") or "").upper() in directional_types.get(direction, set()))
    ]
    if not candidates:
        return None
    selected = sorted(
        candidates,
        key=lambda item: (-score(item), str(item.get("contract_type") or ""), str(item.get("contract_category") or "")),
    )[0]
    return {
        "contract_type": str(selected.get("contract_type")),
        "contract_family": str(selected.get("contract_category")),
        "expiry_type": selected.get("expiry_type"),
        "sentiment": selected.get("sentiment"),
        "symbol": selected.get("underlying_symbol"),
        "source": "deriv_contracts_for",
        "selection_basis": "broker capability + signal direction + timeframe",
    }


def _broker_trade_spec(result, market, capabilities, account_context=None):
    """Build a complete analysis specification from broker capabilities + verified candles.

    Broker-supplied contract metadata is never invented. Strategy fields are
    explicitly deterministic labels derived from the same broker OHLC analysis
    already returned by this endpoint, so the UI never presents an empty
    strategy row as if a broker field were missing.
    """
    caps = capabilities or {}
    contract_types = [str(v) for v in caps.get("available_contract_types", []) if v]
    families = [str(v) for v in caps.get("available_contract_families", []) if v]
    expiry = [str(v) for v in caps.get("expiry_types", []) if v]
    sentiments = [str(v) for v in caps.get("sentiments", []) if v]
    signal = str(result.get("signal") or "Neutral")
    regime = str(result.get("volatility_regime") or "normal")
    factors = [str(v) for v in _as_items(result.get("factors")) if v]
    structure = str(result.get("structure") or "Range")
    direction = "BUY" if "Bullish" in signal else "SELL" if "Bearish" in signal else "HOLD"
    strategy_parts = []
    for factor in factors:
        if factor not in strategy_parts:
            strategy_parts.append(factor)
    if structure not in strategy_parts:
        strategy_parts.append(structure)
    strategy = " + ".join(strategy_parts[:5]) or "Broker OHLC technical analysis"
    category = "Technical analysis · broker OHLC confluence"
    risk_profile = f"{regime.title()} volatility · confidence-gated"
    execution_mode = "Manual command · execution gate enforced"
    entry = f"{direction} only when {signal} baseline is confirmed by the live Deriv quote"
    confirmation = " + ".join(["Deriv live tick", *factors[:3]]) if factors else "Deriv live tick + broker OHLC analysis"
    contract_type = " / ".join(contract_types) or "Broker contract catalogue"
    contract_family = " / ".join(families) or "Broker contract categories"
    duration = None
    return {
        "market_type": market.market,
        "sub_market": market.sub_market or "Broker active-symbol submarket",
        "instrument": market.display_name,
        "trade_type": f"{signal} analysis baseline",
        "direction": direction,
        "contract_type": contract_type,
        "contract_family": contract_family,
        "duration": duration,
        "duration_unit": None,
        "barrier": None,
        "stake": account_context.get("recommended_stake") if account_context else None,
        "risk_budget": account_context.get("risk_budget") if account_context else None,
        "payout": None,
        "strategy": strategy,
        "strategy_category": category,
        "risk_profile": risk_profile,
        "account_type": account_context.get("account_type") if account_context else None,
        "account_balance": account_context.get("balance") if account_context else None,
        "free_margin": account_context.get("free_margin") if account_context else None,
        "execution_mode": execution_mode,
        "entry_condition": entry,
        "confirmation": confirmation,
        "market_regime": regime,
        "quote_source": "Deriv public market-data WebSocket",
        "broker_contract_sentiments": " / ".join(sentiments) or None,
        "broker_expiry_types": " / ".join(expiry) or None,
        "source": "Deriv contracts_for + Deriv OHLC/tick analysis",
    }



@api_view(["GET"])
@permission_classes([IsAuthenticated])
def analysis_data(request):
    symbol = (request.GET.get("symbol") or "R_100").strip().upper()
    timeframe = (request.GET.get("timeframe") or "1m").strip()
    try:
        limit = min(max(int(request.GET.get("limit", 300)), 50), 1000)
    except (TypeError, ValueError):
        limit = 300

    refresh_requested = str(request.GET.get("refresh", "0")).lower() in {"1", "true", "yes"}
    account_refresh_requested = str(request.GET.get("refresh_account", "0")).lower() in {"1", "true", "yes"}
    active_account = get_active_account(request.user, request=request)
    cache_key = "algobot:analysis:v5:" + hashlib.sha256(
        json.dumps([
            request.user.pk,
            active_account.pk if active_account else None,
            symbol,
            timeframe.lower(),
            limit,
        ]).encode("utf-8")
    ).hexdigest()
    cached = None if (refresh_requested or account_refresh_requested) else _safe_cache_get(cache_key)
    if cached is not None:
        return JsonResponse(cached)

    research_data = ResearchDataService()
    try:
        canonical_timeframe = research_data.timeframe(timeframe)
        market = research_data.market(symbol)
    except ValueError as exc:
        return JsonResponse({"status": "error", "message": str(exc)}, status=404)

    refresh_result = None
    # Initialize the optional live quote for requests that do not force refresh.
    live_tick = None
    if refresh_requested:
        try:
            if active_account is None:
                raise RuntimeError("Connect and select a broker account before refreshing historical data.")
            broker_code = str(getattr(active_account.broker, "broker_type", "") or active_account.broker.name).strip().lower()
            if str(market.broker).strip().lower() != broker_code:
                raise RuntimeError("The selected instrument does not belong to your connected broker. Choose an instrument from that broker catalogue.")
            adapter = BrokerRegistry().adapter(active_account.broker, active_account)
            is_tick_history = canonical_timeframe == "tick"
            granularity = None if is_tick_history else int(TIMEFRAMES[canonical_timeframe])
            history_request = adapter.get_chart_history(
                market.symbol,
                mode="ticks" if is_tick_history else "candles",
                count=min(max(limit, 50), 1000),
                granularity=granularity,
            )
            broker_data = asyncio.run(asyncio.wait_for(history_request, timeout=8.0))
            if not isinstance(broker_data, dict) or broker_data.get("symbol") != market.symbol or not isinstance(broker_data.get("items"), list):
                raise RuntimeError("The connected broker returned an invalid historical-data response.")
            if is_tick_history:
                refresh_result = persist_broker_tick_history(market.symbol, broker_data["items"])
                if broker_data["items"]:
                    last = broker_data["items"][-1]
                    live_tick = {"quote": last.get("quote"), "epoch": last.get("epoch"), "symbol": market.symbol}
            else:
                refresh_result = persist_broker_chart_history(market.symbol, canonical_timeframe, broker_data["items"])
                if broker_data["items"]:
                    last = broker_data["items"][-1]
                    live_tick = {"quote": last.get("close"), "epoch": last.get("epoch"), "symbol": market.symbol}
            try:
                latest = asyncio.run(asyncio.wait_for(adapter.get_live_signal_tick(market.symbol), timeout=1.5))
                if latest and latest.get("price") is not None and latest.get("epoch") is not None:
                    live_tick = {
                        "symbol": market.symbol,
                        "quote": latest.get("price"),
                        "bid": latest.get("bid"),
                        "ask": latest.get("ask"),
                        "epoch": latest.get("epoch"),
                    }
                    from apps.market_data.services import MarketDataService
                    MarketDataService().tick_service.ingest(live_tick)
            except Exception:
                logger.warning(
                    "CONNECTED_BROKER_LIVE_QUOTE_UNAVAILABLE user_id=%s account_id=%s symbol=%s",
                    request.user.pk, getattr(active_account, "pk", None), market.symbol,
                    exc_info=True,
                )
            if live_tick:
                live_tick["source"] = "connected_broker"
        except Exception as exc:
            logger.exception(
                "CONNECTED_BROKER_HISTORY_REFRESH_FAILED user_id=%s account_id=%s symbol=%s timeframe=%s",
                request.user.pk, getattr(active_account, "pk", None), market.symbol, canonical_timeframe,
            )
            return JsonResponse(
                {
                    "status": "error",
                    "code": "BROKER_DATA_REFRESH_FAILED",
                    "message": "AlgoBot could not load fresh history from your selected broker. Check the broker connection, instrument support, and timeframe, then try again.",
                    "detail": str(exc),
                    "symbol": market.symbol,
                    "timeframe": canonical_timeframe,
                },
                status=503,
            )

    candles = research_data.candles(market.symbol, canonical_timeframe, limit=limit)

    if not candles:
        return JsonResponse(
            {
                "status": "error",
                "message": "No persisted market candles are available for this symbol/timeframe.",
                "source": "market_data.Candle",
                "symbol": market.symbol,
                "timeframe": canonical_timeframe,
            },
            status=503,
        )

    result = analyze_candles(candles, symbol=market.symbol, timeframe=canonical_timeframe)
    strategy_baseline = _latest_strategy_baseline(
        request, active_account, market.symbol, canonical_timeframe.upper()
    )
    # Broker contract discovery is supplementary to historical research. Do not
    # hold the entire Analysis response open behind an unbounded remote broker
    # call: time-box the lookup and keep all trade eligibility blocked when the
    # broker has not authoritatively confirmed its capabilities.
    capability_future = None
    try:
        if active_account is not None and getattr(active_account.broker, "broker_type", "") == "deriv":
            capability_future = _ANALYSIS_CONTRACT_EXECUTOR.submit(
                _authenticated_contract_capabilities, active_account, market.symbol
            )
        else:
            capability_future = _ANALYSIS_CONTRACT_EXECUTOR.submit(fetch_contracts_for, market.symbol)
        broker_capabilities = capability_future.result(timeout=ANALYSIS_CONTRACT_TIMEOUT_SECONDS)
        if not isinstance(broker_capabilities, dict):
            raise RuntimeError("Broker returned an invalid contract capability payload")
    except Exception as exc:
        if capability_future is not None:
            capability_future.cancel()
        logger.warning(
            "analysis_contract_capabilities_unavailable",
            extra={"symbol": market.symbol, "timeout_seconds": ANALYSIS_CONTRACT_TIMEOUT_SECONDS, "error": str(exc)[:180]},
        )
        broker_capabilities = {
            "symbol": market.symbol,
            "source": "unavailable",
            "available": [],
            "available_contract_types": [],
            "available_contract_families": [],
            "expiry_types": [],
            "sentiments": [],
            "reason": "Broker contract capabilities were not confirmed within the Analysis response budget; trading remains blocked until the broker confirms them.",
        }
    # The analysis page is also an AI inference surface, but only from the
    # same broker-ingested candles shown above. No heuristic confidence is
    # promoted to an executable signal.
    ai_result = {
        "status": "unavailable",
        "decision": None,
        "signal": None,
        "confidence": None,
        "models_used": 0,
        "model_types": [],
        "reason": "A validated trained ensemble is required before an analysis can become an executable signal.",
    }
    if len(candles) >= 25:
        try:
            prediction = PredictionService().predict(
                market.symbol,
                canonical_timeframe,
                {
                    "candles": candles,
                    "market_data": {
                        **candles[-1],
                        "price": candles[-1].get("close"),
                    },
                    "indicators": result.get("indicators", {}),
                    "smart_money": {
                        "confluence_score": result.get("technical_score", 0) / 100.0,
                        "structure": result.get("market_structure", {}),
                    },
                },
            )
            consensus = prediction.payload.get("consensus") or {}
            recommendation = RecommendationService().recommend(market.symbol, prediction, user=request.user)
            models_used = int(consensus.get("models_used", 0) or 0)
            raw_confidence = consensus.get("confidence")
            confidence = float(raw_confidence) * 100.0 if raw_confidence is not None else None
            raw_probability = consensus.get("probability")
            probability = float(raw_probability) if raw_probability is not None else None
            raw_agreement = consensus.get("agreement")
            agreement = float(raw_agreement) if raw_agreement is not None else None
            if confidence is not None and (not math.isfinite(confidence) or not 0 <= confidence <= 100):
                confidence = None
            if probability is not None and (not math.isfinite(probability) or not 0 <= probability <= 1):
                probability = None
            if agreement is not None and (not math.isfinite(agreement) or not 0 <= agreement <= 1):
                agreement = None
            raw_decision = str(consensus.get("decision") or "").upper()
            decision = raw_decision if raw_decision in {"BUY", "SELL", "AVOID"} else None
            valid_ai_output = models_used > 0 and decision in {"BUY", "SELL"} and confidence is not None and probability is not None and agreement is not None
            ai_result = {
                "status": "ok" if valid_ai_output and recommendation.recommendation == decision else "no_trade" if models_used > 0 else "unavailable",
                "decision": decision,
                "signal": (
                    "Strong Bullish" if valid_ai_output and recommendation.recommendation == "BUY" and decision == "BUY" and confidence >= 80
                    else "Bullish" if valid_ai_output and recommendation.recommendation == "BUY" and decision == "BUY"
                    else "Strong Bearish" if valid_ai_output and recommendation.recommendation == "SELL" and decision == "SELL" and confidence >= 80
                    else "Bearish" if valid_ai_output and recommendation.recommendation == "SELL" and decision == "SELL"
                    else None
                ),
                "confidence": round(confidence, 2) if confidence is not None else None,
                "models_used": models_used,
                "model_types": consensus.get("model_types", []),
                "probability": probability,
                "agreement": agreement,
                "recommendation": recommendation.recommendation if models_used > 0 else None,
                "recommendation_confidence": float(recommendation.confidence) if models_used > 0 else None,
                "prediction_id": prediction.id,
                "reason": recommendation.reason if models_used > 0 else "No validated trained model is currently available.",
                "source": prediction.payload.get("source"),
            }
        except Exception as exc:
            logger.warning(
                "Analysis AI inference unavailable",
                extra={"symbol": market.symbol, "timeframe": canonical_timeframe, "error": str(exc)[:200]},
            )
            ai_result = {
                "status": "unavailable",
                "decision": None,
                "signal": None,
                "confidence": None,
                "models_used": 0,
                "model_types": [],
                "probability": None,
                "agreement": None,
                "recommendation": None,
                "recommendation_confidence": None,
                "prediction_id": None,
                "reason": "AI analysis is currently unavailable; no AI signal or confidence was substituted.",
                "source": None,
            }
    result["ai"] = ai_result
    result["signal"] = ai_result["signal"]
    result["confidence"] = ai_result["confidence"]
    result["score"] = result.get("technical_score")
    strategy_direction = str(strategy_baseline.signal or "").upper() if strategy_baseline else None
    strategy_age = (
        max(0, int((timezone.now() - strategy_baseline.timestamp).total_seconds()))
        if strategy_baseline else None
    )
    strategy_fresh = strategy_age is not None and strategy_age <= STRATEGY_BASELINE_MAX_AGE_SECONDS
    strategy_ready = strategy_fresh and strategy_direction in {"BUY", "SELL"}
    ai_direction = ai_result.get("decision")
    strategy_confluence = strategy_ready and ai_direction in {"BUY", "SELL"} and strategy_direction == ai_direction
    result["execution_gate"] = {
        "data_fresh": False,
        "sufficient_history": len(candles) >= 251,
        "strategy_ready": strategy_ready,
        "strategy_confluence": strategy_confluence,
        "ai_ready": ai_result["models_used"] > 0 and ai_result["decision"] in {"BUY", "SELL"} and ai_result.get("confidence") is not None and ai_result.get("recommendation") == ai_result["decision"],
        "broker_contracts_confirmed": bool(
            active_account is not None
            and getattr(active_account.broker, "broker_type", "") == "deriv"
            and broker_capabilities.get("source") == "deriv_authenticated_contracts_for"
            and broker_capabilities.get("available_contract_types")
        ),
        "account_scope_confirmed": bool(active_account is not None and getattr(active_account, "user_id", request.user.pk) == request.user.pk),
        "account_ready": False,
        "risk_ready": False,
        "live_quote_confirmed": False,
        "live_quote_fresh": False,
        "ready": False,
        "reason": "Final execution readiness requires fresh market data, a ready selected account, risk capacity, broker capabilities and a fresh live quote.",
    }
    account_context = None
    broker_data = None
    if active_account is not None:
        try:
            if account_refresh_requested:
                synced_account, broker_data = asyncio.run(
                    asyncio.wait_for(
                        SynchronizationService().sync_account(active_account),
                        timeout=8.0,
                    )
                )
                active_account = synced_account
            account_context = build_account_risk_context(
                request.user,
                active_account,
                signal=result.get("signal"),
                confidence=result.get("confidence"),
                volatility=result.get("volatility_regime"),
                broker_data=broker_data,
            )
        except Exception as exc:
            if account_refresh_requested:
                return JsonResponse(
                    {
                        "status": "error",
                        "code": "BROKER_ACCOUNT_CONTEXT_FAILED",
                        "message": "The selected broker account could not be refreshed, so account-dependent risk and sizing values were not substituted.",
                        "detail": str(exc),
                    },
                    status=503,
                )
    result["account_context"] = account_context
    result["trade_spec"] = _broker_trade_spec(
        result, market, broker_capabilities, account_context
    )
    result["contract_capabilities"] = broker_capabilities
    snapshot = MarketSnapshot.objects.filter(symbol=market).only("last_price", "bid", "ask", "change_percent").first()
    if refresh_requested:
        # The live broker tick is the authoritative current price. The stored
        # snapshot remains useful for bid/ask/change context, but must never
        # override the current broker quote in Analysis.
        try:
            live_tick
        except UnboundLocalError:
            live_tick = None
        if live_tick and live_tick.get("quote") is not None:
            result["price"] = float(live_tick["quote"])
    result["snapshot"] = (
        {
            "last_price": float(snapshot.last_price),
            "bid": float(snapshot.bid) if snapshot.bid is not None else None,
            "ask": float(snapshot.ask) if snapshot.ask is not None else None,
            "change_percent": float(snapshot.change_percent),
        }
        if snapshot
        else None
    )
    latest_epoch = int(candles[-1]["epoch"])
    age_seconds = max(0, int(time.time()) - latest_epoch)
    result["data_provenance"] = {
        "source": "market_data.Candle",
        "broker": "Deriv",
        "storage": "database",
        "refresh_requested": refresh_requested,
        "refresh_result": refresh_result,
        "symbol": market.symbol,
        "timeframe": canonical_timeframe,
        "candle_count": len(candles),
        "first_epoch": candles[0]["epoch"],
        "last_epoch": latest_epoch,
        "age_seconds": age_seconds,
        "fresh": age_seconds <= max(120, TIMEFRAMES[canonical_timeframe] * 2),
        "candle_source": "connected_broker" if TIMEFRAMES[canonical_timeframe] >= 60 else "tick_stream",
    }
    result["execution_gate"]["data_fresh"] = bool(
        result["data_provenance"]["age_seconds"] <= max(120, TIMEFRAMES[canonical_timeframe] * 2)
    )
    live_quote_age = None
    if refresh_requested and live_tick and live_tick.get("quote") is not None and live_tick.get("epoch") is not None:
        live_quote_age = max(0, int(time.time()) - int(live_tick["epoch"]))
    result["live_quote"] = {
        "price": float(live_tick["quote"]) if refresh_requested and live_tick and live_tick.get("quote") is not None else None,
        "epoch": int(live_tick["epoch"]) if refresh_requested and live_tick and live_tick.get("epoch") is not None else None,
        "age_seconds": live_quote_age,
        "fresh": live_quote_age is not None and live_quote_age <= 5,
        "source": "connected_broker" if live_tick else None,
    }
    result["execution_gate"]["live_quote_confirmed"] = bool(
        refresh_requested and live_tick and live_tick.get("quote") is not None
    )
    result["execution_gate"]["live_quote_fresh"] = bool(result["live_quote"]["fresh"])
    result["execution_gate"]["account_ready"] = bool(
        active_account is not None
        and getattr(active_account, "is_connection_eligible", False)
    )
    recommended_stake = account_context.get("recommended_stake") if account_context else None
    try:
        result["execution_gate"]["risk_ready"] = recommended_stake is not None and float(recommended_stake) > 0
    except (TypeError, ValueError):
        result["execution_gate"]["risk_ready"] = False
    result["execution_gate"]["ready"] = all(
        (
            result["execution_gate"]["data_fresh"],
            result["execution_gate"]["sufficient_history"],
            result["execution_gate"]["ai_ready"],
            result["execution_gate"]["broker_contracts_confirmed"],
            result["execution_gate"]["account_scope_confirmed"],
            result["execution_gate"]["account_ready"],
            result["execution_gate"]["risk_ready"],
            result["execution_gate"]["live_quote_confirmed"],
            result["execution_gate"]["live_quote_fresh"],
            result["execution_gate"]["strategy_ready"],
            result["execution_gate"]["strategy_confluence"],
        )
    )
    result["symbol"] = market.symbol
    if not result["execution_gate"]["ready"]:
        result["trade_spec"]["direction"] = None
        result["trade_spec"]["entry_condition"] = "NO TRADE until every execution gate is confirmed"

    gate = result["execution_gate"]
    technical_score = result.get("technical_score")
    ai_ready = bool(gate["ai_ready"])
    broker_ready = bool(gate["broker_contracts_confirmed"])
    account_ready = bool(gate["account_scope_confirmed"] and gate["account_ready"])
    live_ready = bool(gate["live_quote_confirmed"] and gate["live_quote_fresh"])
    risk_ready = bool(gate["risk_ready"])
    result["research_state"] = "READY" if gate["data_fresh"] else "STALE"
    result["broker_state"] = "BROKER_CONNECTED" if live_ready and broker_ready and account_ready else "BROKER_UNAVAILABLE"
    result["analysis_layers"] = {
        "market_data": {
            "state": "READY" if gate["data_fresh"] else "STALE",
            "source": "Deriv market data",
            "candle_count": len(candles),
            "fresh": bool(gate["data_fresh"]),
        },
        "technical": {
            "state": "READY" if technical_score is not None else "UNAVAILABLE",
            "score": technical_score,
            "indicators": result.get("indicators", {}),
            "structure": result.get("structure"),
            "volatility_regime": result.get("volatility_regime"),
            "factors": result.get("factors") or [],
        },
        "strategy": {
            "state": "READY" if strategy_ready else "STALE" if strategy_baseline else "UNAVAILABLE",
            "direction": strategy_direction if strategy_ready else None,
            "confidence": float(strategy_baseline.confidence) if strategy_baseline and strategy_baseline.confidence is not None else None,
            "timestamp": strategy_baseline.timestamp.isoformat() if strategy_baseline else None,
            "age_seconds": strategy_age,
            "strategy": strategy_baseline.strategy.name if strategy_baseline else None,
            "version": strategy_baseline.strategy.version if strategy_baseline else None,
            "evidence": (strategy_baseline.metadata or {}).get("criteria", {}) if strategy_baseline else [],
        },
        "ai": {
            "state": "READY" if ai_ready else result["ai"].get("status", "not_ready"),
            "decision": result["ai"].get("decision"),
            "confidence": result["ai"].get("confidence"),
            "models_used": result["ai"].get("models_used", 0),
            "agreement": result["ai"].get("agreement"),
            "source": result["ai"].get("source"),
        },
    }
    evidence = []
    for key, passed, label in (
        ("market_data", gate["data_fresh"], "fresh market data"),
        ("technical", technical_score is not None, "technical evidence"),
        ("strategy", strategy_ready, "fresh strategy result"),
        ("strategy_confluence", strategy_confluence, "strategy and AI direction agree"),
        ("ai", ai_ready, "validated AI decision"),
        ("broker", broker_ready, "broker contract capability"),
        ("account", account_ready, "selected account"),
        ("risk", risk_ready, "risk capacity"),
        ("live_quote", live_ready, "fresh live quote"),
    ):
        evidence.append({"layer": key, "condition": label, "passed": bool(passed)})
    result["confluence"] = {
        "state": "CONFIRMED" if all(item["passed"] for item in evidence) else "CONDITIONAL",
        "direction": result.get("trade_spec", {}).get("direction") if gate["ready"] else None,
        "evidence": evidence,
        "score": None,
        "note": "Confluence is evidence alignment; it is not an execution fact.",
    }
    result["signal_validation"] = {
        "state": "ACTIONABLE" if gate["ready"] else "WAITING_FOR_CONFIRMATION",
        "signal": result.get("signal") if gate["ready"] else None,
        "generated_at": result.get("data_provenance", {}).get("last_epoch"),
        "expires_after_seconds": max(120, TIMEFRAMES[canonical_timeframe] * 2),
        "no_look_ahead": True,
        "execution_separate": True,
    }
    if not refresh_requested and not account_refresh_requested:
        _safe_cache_set(cache_key, result, ANALYSIS_CACHE_SECONDS)
    return JsonResponse(result)


def _analysis_markets(force_refresh=False):
    # Do not treat an empty cached list as a valid catalogue: an earlier
    # startup before the market stream synced must not hide newly synced symbols.
    cache_key = "algobot:analysis:markets:v2"
    cached = None if force_refresh else _safe_cache_get(cache_key)
    if cached:
        return cached
    markets = list(
        MarketDataService.symbols.catalogue(
            broker="deriv", active=True, tradable=True
        ).values("symbol", "display_name", "market", "sub_market")
    )
    if markets:
        _safe_cache_set(cache_key, markets, ANALYSIS_MARKETS_CACHE_SECONDS)
    return markets


def _run_analysis_market_catalogue_sync():
    """Refresh Deriv's catalogue off-request so an upstream timeout cannot stall Analysis."""
    from django.db import close_old_connections

    close_old_connections()
    try:
        synced = sync_active_symbols()
        logger.info("analysis_market_catalogue_sync_completed", extra={"symbols_synced": synced})
        return synced
    except Exception:
        logger.warning("analysis_market_catalogue_sync_failed", exc_info=True)
        return 0
    finally:
        close_old_connections()


def _schedule_analysis_market_catalogue_sync():
    """Coalesce refresh requests into one bounded in-process background task."""
    global _analysis_market_sync_future
    with _ANALYSIS_MARKET_SYNC_LOCK:
        if _analysis_market_sync_future is not None and not _analysis_market_sync_future.done():
            return False
        _analysis_market_sync_future = _ANALYSIS_MARKET_SYNC_EXECUTOR.submit(
            _run_analysis_market_catalogue_sync
        )
        return True


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def analysis_markets(request):
    force_refresh = str(request.query_params.get("refresh") or "").lower() in {"1", "true", "yes"}
    markets = _analysis_markets(force_refresh=force_refresh)
    refresh_scheduled = False
    if force_refresh or not markets:
        # Never perform a remote Deriv WebSocket request inside an HTTP request.
        # The browser receives the last authoritative catalogue immediately;
        # the next poll reads the database after this coalesced refresh completes.
        refresh_scheduled = _schedule_analysis_market_catalogue_sync()
        if markets:
            markets = _analysis_markets(force_refresh=True)
    payload = {"markets": markets}
    if not markets:
        payload.update({
            "status": "unavailable",
            "code": "MARKET_CATALOGUE_UNAVAILABLE",
            "refreshing": refresh_scheduled,
            "detail": (
                "The live Deriv catalogue refresh is running in the background. "
                "Retry shortly; no placeholder instruments have been added."
            ),
        })
    else:
        payload.update({
            "status": "ok",
            "count": len(markets),
            "refreshing": refresh_scheduled,
        })
    return JsonResponse(payload)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def analysis_contracts(request):
    symbol = (request.GET.get("symbol") or "").strip().upper()
    if not symbol:
        return JsonResponse({"status": "error", "code": "SYMBOL_REQUIRED", "message": "A market symbol is required."}, status=400)
    try:
        market = MarketDataService.symbols.catalogue(
            active=True, tradable=True, symbol=symbol
        ).get()
    except MarketSymbol.DoesNotExist:
        return JsonResponse({"status": "error", "code": "MARKET_UNAVAILABLE", "message": "The selected market is not currently available from the broker catalogue."}, status=404)
    account = get_active_account(request.user, request=request)
    if account is None:
        return JsonResponse({"status": "error", "code": "NO_ACTIVE_BROKER_ACCOUNT", "message": "Select a connected Deriv broker account before loading contract capabilities."}, status=409)
    if account.broker.broker_type != "deriv":
        return JsonResponse({"status": "error", "code": "BROKER_NOT_SUPPORTED", "message": "Contract capability synchronization currently requires the selected Deriv account."}, status=422)
    try:
        account, _broker_data = asyncio.run(asyncio.wait_for(SynchronizationService().sync_account(account), timeout=8.0))
        capabilities = _authenticated_contract_capabilities(account, market.symbol)
    except Exception as exc:
        return JsonResponse(
            {
                "status": "error",
                "code": "BROKER_CONTRACT_DATA_FAILED",
                "message": "Deriv contract capabilities could not be confirmed from the selected broker account.",
                "detail": str(exc),
                "symbol": market.symbol,
            },
            status=503,
        )
    direction = str(request.GET.get("direction") or "").upper()
    timeframe = str(request.GET.get("timeframe") or "").upper()
    selected_contract = _select_validated_contract(capabilities, direction=direction, timeframe=timeframe)
    return JsonResponse(
        {
            "status": "ok",
            "broker": "Deriv",
            "symbol": market.symbol,
            "display_name": market.display_name,
            "market": market.market,
            "sub_market": market.sub_market,
            "account": {
                "account_id": getattr(account, "account_id", None),
                "account_type": getattr(account, "account_type", None),
                "currency": getattr(account, "currency", None),
                "credential_status": getattr(account, "credential_status", None),
                "token_status": getattr(account, "token_status", None),
            },
            "capabilities": capabilities,
            "selected_contract": selected_contract,
        }
    )


@api_view(["GET"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_account_context(request):
    """Return the selected broker account's fresh balance and risk context."""
    account = get_active_account(request.user, request=request)
    if account is None:
        return JsonResponse(
            {"status": "error", "code": "NO_ACTIVE_BROKER_ACCOUNT", "message": "No connected broker account is selected."},
            status=409,
        )
    try:
        account, broker_data = asyncio.run(
            asyncio.wait_for(
                SynchronizationService().sync_account(account),
                timeout=8.0,
            )
        )
        context = build_account_risk_context(request.user, account, broker_data=broker_data)
    except Exception as exc:
        logger.exception(
            "broker_account_context_refresh_failed",
            extra={
                "user_id": request.user.pk,
                "broker_account_id": account.pk,
                "broker_type": getattr(getattr(account, "broker", None), "broker_type", None),
                "error_type": exc.__class__.__name__,
            },
        )
        return JsonResponse(
            {
                "status": "error",
                "code": "BROKER_ACCOUNT_CONTEXT_FAILED",
                "message": "The selected broker account could not be refreshed; no synthetic balance or risk values were substituted.",
                "detail": str(exc),
            },
            status=503,
        )
    return JsonResponse({"status": "ok", "account": context, "broker_data": broker_data})


@api_view(["POST"])
@permission_classes([IsAuthenticated, BrokerOnboardingRequired])
def broker_proposal(request):
    """Return a live Deriv proposal using the selected account and risk-capped amount.

    This endpoint only prices a concrete contract; it never buys it. Every
    proposal parameter is supplied by the caller or returned by Deriv. The
    default amount comes from the selected account's risk budget.
    """
    if request.method != "POST":
        return JsonResponse({"status": "error", "code": "METHOD_NOT_ALLOWED", "message": "Use POST to request a broker proposal."}, status=405)
    try:
        payload = json.loads(request.body or "{}")
    except (TypeError, ValueError):
        return JsonResponse({"status": "error", "code": "INVALID_JSON", "message": "A valid JSON proposal request is required."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "error", "code": "INVALID_PROPOSAL_OBJECT", "message": "A JSON object is required."}, status=400)

    symbol = str(payload.get("symbol") or "").strip().upper()
    contract_type = str(payload.get("contract_type") or "").strip().upper()
    if not symbol or not contract_type:
        return JsonResponse({"status": "error", "code": "CONTRACT_PARAMETERS_REQUIRED", "message": "Symbol and broker contract type are required."}, status=400)

    confidence = payload.get("confidence")
    if confidence is not None:
        try:
            confidence_decimal = Decimal(str(confidence))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({"status": "error", "code": "INVALID_CONFIDENCE", "message": "Confidence must be a finite number from 0 to 100."}, status=400)
        if not confidence_decimal.is_finite() or confidence_decimal < 0 or confidence_decimal > 100:
            return JsonResponse({"status": "error", "code": "INVALID_CONFIDENCE", "message": "Confidence must be a finite number from 0 to 100."}, status=400)
        confidence = float(confidence_decimal)

    duration = payload.get("duration")
    if duration is not None:
        try:
            duration_decimal = Decimal(str(duration))
            if not duration_decimal.is_finite() or duration_decimal != duration_decimal.to_integral_value():
                raise ValueError("duration must be a whole number")
            duration = int(duration_decimal)
        except (InvalidOperation, TypeError, ValueError, OverflowError):
            return JsonResponse({"status": "error", "code": "INVALID_DURATION", "message": "Duration must be a positive whole number."}, status=400)
        if duration < 1 or duration > 100000:
            return JsonResponse({"status": "error", "code": "INVALID_DURATION", "message": "Duration must be between 1 and 100000."}, status=400)
    duration_unit = str(payload.get("duration_unit") or "s").lower()
    if duration_unit not in {"s", "m", "h", "d", "t"}:
        return JsonResponse({"status": "error", "code": "INVALID_DURATION_UNIT", "message": "Unsupported contract duration unit."}, status=400)
    basis = str(payload.get("basis") or "stake").lower()
    if basis != "stake":
        return JsonResponse({"status": "error", "code": "UNSUPPORTED_PROPOSAL_BASIS", "message": "Risk-capped proposals currently support stake basis only."}, status=422)

    try:
        market = MarketDataService.symbols.catalogue(
            active=True, tradable=True, symbol=symbol
        ).get()
    except MarketSymbol.DoesNotExist:
        return JsonResponse({"status": "error", "code": "MARKET_UNAVAILABLE", "message": "The selected market is not currently available from the broker catalogue."}, status=404)

    account = get_active_account(request.user, request=request)
    if account is None:
        return JsonResponse({"status": "error", "code": "NO_ACTIVE_BROKER_ACCOUNT", "message": "Select a connected broker account before requesting a proposal."}, status=409)

    try:
        synced_account, _broker_data = asyncio.run(
            asyncio.wait_for(
                SynchronizationService().sync_account(account),
                timeout=8.0,
            )
        )
        account = synced_account
        capabilities = fetch_contracts_for(symbol)
        allowed = {str(v).upper() for v in capabilities.get("available_contract_types", [])}
        if contract_type not in allowed:
            return JsonResponse({"status": "error", "code": "CONTRACT_NOT_AVAILABLE", "message": f"{contract_type} is not currently offered by Deriv for {symbol}.", "available_contract_types": sorted(allowed)}, status=422)

        risk_context = build_account_risk_context(
            request.user,
            account,
            signal=payload.get("signal"),
            confidence=confidence,
            volatility=payload.get("volatility"),
            broker_data=_broker_data,
        )
        amount = payload.get("amount")
        if amount in (None, ""):
            amount = risk_context["recommended_stake"]
        try:
            amount_decimal = Decimal(str(amount))
        except (InvalidOperation, TypeError, ValueError):
            return JsonResponse({"status": "error", "code": "INVALID_AMOUNT", "message": "Amount must be a finite positive number."}, status=400)
        if not amount_decimal.is_finite():
            return JsonResponse({"status": "error", "code": "INVALID_AMOUNT", "message": "Amount must be a finite positive number."}, status=400)
        recommended_decimal = Decimal(str(risk_context["recommended_stake"]))
        if amount_decimal <= 0:
            return JsonResponse({"status": "error", "code": "NO_RISK_BUDGET", "message": "The selected account has no broker-available risk budget for this proposal.", "account_context": risk_context}, status=422)
        if amount_decimal > recommended_decimal:
            return JsonResponse({"status": "error", "code": "RISK_BUDGET_EXCEEDED", "message": "Requested stake exceeds the selected account's calculated risk budget.", "requested_amount": str(amount_decimal), "recommended_stake": str(recommended_decimal), "account_context": risk_context}, status=422)

        from apps.brokers.deriv_execution import DerivTradingOperations
        proposal = asyncio.run(
            asyncio.wait_for(
                DerivTradingOperations(account).proposal(
                    symbol=symbol,
                    contract_type=contract_type,
                    amount=amount_decimal,
                    currency=account.currency,
                    duration=duration,
                    duration_unit=duration_unit,
                    basis=basis,
                    barrier=payload.get("barrier"),
                    multiplier=payload.get("multiplier"),
                    growth_rate=payload.get("growth_rate"),
                ),
                timeout=8.0,
            )
        )
    except Exception as exc:
        return JsonResponse({"status": "error", "code": "BROKER_PROPOSAL_FAILED", "message": "Deriv did not return a usable proposal for the supplied contract parameters.", "detail": str(exc)}, status=502)

    return JsonResponse({
        "status": "ok",
        "broker": "Deriv",
        "symbol": symbol,
        "contract_type": contract_type,
        "account_context": risk_context,
        "proposal": proposal,
    })
