"""Canonical append-only signal-to-execution decision tape."""
from __future__ import annotations

from django.db import transaction

from .models import SignalDecisionEvent


def record_signal_event(
    *, event_type: str, status: str, correlation_id: str,
    user=None, prediction=None, decision: str = "", reason: str = "",
    execution_order_id: str = "", broker_order_id: str = "",
    risk_assessment_id: str = "", broker_report_id: str = "",
    broker_latency_ms=None, payload=None,
):
    """Persist a minimal event with a stable correlation key.

    The tape intentionally stores identifiers and decision evidence, not
    credentials, bearer tokens, raw broker auth payloads or secrets.
    """
    if not correlation_id:
        return None
    safe_payload = payload if isinstance(payload, dict) else {}
    event = SignalDecisionEvent.objects.create(
        correlation_id=str(correlation_id)[:80], user=user,
        prediction=prediction, event_type=str(event_type)[:48],
        decision=str(decision or "")[:24], status=str(status or "unknown")[:32],
        reason=str(reason or "")[:4000],
        execution_order_id=str(execution_order_id or "")[:80],
        broker_order_id=str(broker_order_id or "")[:120],
        risk_assessment_id=str(risk_assessment_id or "")[:80],
        broker_report_id=str(broker_report_id or "")[:80],
        broker_latency_ms=broker_latency_ms,
        payload=safe_payload,
    )
    return event


def prediction_correlation_id(prediction):
    return f"prediction:{prediction.pk}" if prediction is not None and prediction.pk else ""


def record_order_event(order, event_type, status, reason="", *, risk_assessment=None, payload=None):
    context = getattr(order, "validation_context", {}) or {}
    routing = getattr(order, "routing_context", {}) or {}
    prediction_id = context.get("prediction_id") or context.get("ai_prediction_id") or routing.get("prediction_id") or routing.get("ai_prediction_id")
    prediction = None
    if prediction_id:
        from .models import Prediction
        prediction = Prediction.objects.filter(pk=prediction_id).first()
    is_broker_order = hasattr(order, "broker_order_id")
    fallback_id = f"broker-order:{order.pk}" if is_broker_order else f"execution-order:{order.pk}"
    correlation_id = prediction_correlation_id(prediction) if prediction else str(
        context.get("correlation_id") or routing.get("correlation_id") or fallback_id
    )
    return record_signal_event(
        event_type=event_type, status=status, correlation_id=correlation_id,
        user=getattr(order, "user", None), prediction=prediction,
        decision=str(getattr(order, "direction", "") or ""), reason=reason,
        execution_order_id="" if is_broker_order else str(order.pk),
        broker_order_id=str(getattr(order, "broker_order_id", "") or order.pk) if is_broker_order else "",
        risk_assessment_id=str(getattr(risk_assessment, "pk", "") or ""),
        payload=payload or {"symbol": getattr(order, "symbol", "")},
    )
