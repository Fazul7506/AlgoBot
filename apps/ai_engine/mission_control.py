"""Read-only, broker-grounded telemetry for the AI training mission-control UI."""
from __future__ import annotations

from datetime import timedelta

from django.conf import settings
from django.db.models import Count, OuterRef, Q, Subquery
from django.utils import timezone

from apps.ai_engine.models import AIModel, AnomalyEvent, MarketRegime, Prediction, SignalDecisionEvent
from apps.market_data.models import MarketSymbol, Tick


def build_mission_control_snapshot(*, user, limit: int = 40) -> dict:
    """Build a live scanner view exclusively from persisted provider observations.

    Queries are bounded to the displayed catalogue and recent telemetry windows.
    Missing ticks, quotes, predictions, regimes, and drift measurements remain
    unknown. This endpoint is diagnostic; it cannot authorize orders.
    """
    now = timezone.now()
    max_age = max(1, int(getattr(settings, "BROKER_MARKET_DATA_MAX_AGE_SECONDS", 30)))
    recent_cutoff = now - timedelta(seconds=60)
    prediction_cutoff = now - timedelta(seconds=max_age * 2)
    regime_cutoff = now - timedelta(hours=24)

    latest_tick = Tick.objects.filter(symbol_id=OuterRef("pk")).order_by("-epoch", "-received_at")
    symbols = list(
        MarketSymbol.objects.filter(is_active=True, is_tradable=True)
        .annotate(
            last_tick_quote=Subquery(latest_tick.values("quote")[:1]),
            last_tick_received_at=Subquery(latest_tick.values("received_at")[:1]),
            last_tick_bid=Subquery(latest_tick.values("bid")[:1]),
            last_tick_ask=Subquery(latest_tick.values("ask")[:1]),
            last_tick_spread=Subquery(latest_tick.values("spread")[:1]),
            last_tick_bid_ask_source=Subquery(latest_tick.values("bid_ask_source")[:1]),
            tick_velocity=Count("ticks", filter=Q(ticks__received_at__gte=recent_cutoff)),
        )
        .order_by("symbol")[: max(1, min(int(limit), 100))]
        .values(
            "id", "symbol", "broker", "display_name", "last_tick_quote",
            "last_tick_received_at", "last_tick_bid", "last_tick_ask",
            "last_tick_spread", "last_tick_bid_ask_source", "tick_velocity",
        )
    )
    if not symbols:
        return {
            "generated_at": now.isoformat(), "source": "persisted_broker_observations",
            "market_count": 0, "live_count": 0, "stale_count": 0,
            "no_tick_count": 0, "markets": [], "models": _model_telemetry(),
            "decision_tape": _decision_tape(user),
        }

    names = [item["symbol"] for item in symbols]
    predictions = {}
    for prediction in (
        Prediction.objects.filter(user=user, symbol__in=names, created_at__gte=prediction_cutoff)
        .order_by("symbol", "-created_at")
    ):
        predictions.setdefault(prediction.symbol, prediction)
    regimes = {}
    for regime in (
        MarketRegime.objects.filter(user=user, symbol__in=names, timestamp__gte=regime_cutoff)
        .order_by("symbol", "-timestamp")
    ):
        regimes.setdefault(regime.symbol, regime)
    anomalies = {}
    for anomaly in (
        AnomalyEvent.objects.filter(user=user, symbol__in=names, timestamp__gte=regime_cutoff)
        .order_by("symbol", "-timestamp")
    ):
        anomalies.setdefault(anomaly.symbol, anomaly)

    markets = []
    live_count = stale_count = 0
    for item in symbols:
        received_at = item["last_tick_received_at"]
        age = max(0.0, (now - received_at).total_seconds()) if received_at else None
        live = age is not None and age <= max_age
        if live:
            live_count += 1
        elif received_at:
            stale_count += 1
        prediction = predictions.get(item["symbol"])
        prediction_age = max(0.0, (now - prediction.created_at).total_seconds()) if prediction else None
        regime = regimes.get(item["symbol"])
        anomaly = anomalies.get(item["symbol"])
        broker_quote = (
            item["last_tick_bid_ask_source"] == "broker"
            and item["last_tick_bid"] is not None and item["last_tick_ask"] is not None
        )
        markets.append({
            "symbol": item["symbol"], "display_name": item["display_name"], "broker": item["broker"],
            "feed_state": "LIVE" if live else "STALE" if received_at else "NO_TICK",
            "last_price": str(item["last_tick_quote"]) if item["last_tick_quote"] is not None else None,
            "last_tick_age_seconds": round(age, 2) if age is not None else None,
            "tick_velocity_per_minute": item["tick_velocity"],
            "spread": str(item["last_tick_spread"]) if broker_quote else None,
            "spread_source": "broker" if broker_quote else "unavailable",
            "prediction": prediction.prediction if prediction else None,
            "prediction_confidence": round(float(prediction.confidence), 2) if prediction else None,
            "prediction_age_seconds": round(prediction_age, 2) if prediction_age is not None else None,
            "prediction_heads": (prediction.payload or {}).get("prediction_heads", {}) if prediction else {},
            "regime": regime.regime if regime else "unknown",
            "regime_confidence": round(float(regime.confidence), 2) if regime else None,
            "anomaly": anomaly.anomaly_type if anomaly else None,
            "anomaly_score": round(float(anomaly.score), 4) if anomaly else None,
        })
    markets.sort(key=lambda row: (row["feed_state"] != "LIVE", -(row["tick_velocity_per_minute"] or 0), row["symbol"]))
    return {
        "generated_at": now.isoformat(), "source": "persisted_broker_observations",
        "market_count": len(markets), "live_count": live_count, "stale_count": stale_count,
        "no_tick_count": len(markets) - live_count - stale_count,
        "markets": markets, "models": _model_telemetry(),
        "decision_tape": _decision_tape(user),
    }


def _decision_tape(user) -> list[dict]:
    """Return a bounded user-scoped trace of decisions and execution facts."""
    rows = SignalDecisionEvent.objects.filter(user=user).order_by("-created_at")[:50]
    return [
        {
            "correlation_id": row.correlation_id,
            "event_type": row.event_type,
            "decision": row.decision or None,
            "status": row.status,
            "reason": row.reason,
            "execution_order_id": row.execution_order_id or None,
            "broker_order_id": row.broker_order_id or None,
            "risk_assessment_id": row.risk_assessment_id or None,
            "broker_report_id": row.broker_report_id or None,
            "broker_latency_ms": row.broker_latency_ms,
            "created_at": row.created_at.isoformat(),
            "payload": row.payload if isinstance(row.payload, dict) else {},
        }
        for row in rows
    ]


def _model_telemetry() -> list[dict]:
    rows = []
    for model in AIModel.objects.filter(status__in=("active", "champion")).order_by("algorithm", "-created_at")[:30]:
        metadata = model.metadata if isinstance(model.metadata, dict) else {}
        drift = metadata.get("drift_status") or metadata.get("drift_state")
        rows.append({
            "algorithm": model.algorithm, "name": model.name, "version": model.version,
            "status": model.status, "accuracy": round(float(model.accuracy) * 100, 2),
            "drift_status": str(drift) if drift else "not_measured",
            "feature_drift_status": str(metadata.get("feature_drift_status") or "not_measured"),
            "target_head": str(metadata.get("target_head") or "triple_barrier_consensus"),
            "execution_eligible": bool(metadata.get("execution_eligible", True)),
        })
    return rows
