"""Decision-tape hooks for persisted broker reconciliation records."""
from django.db.models.signals import post_save
from django.dispatch import receiver

from .models import TradeReconciliation, Order as BrokerOrder


@receiver(post_save, sender=TradeReconciliation, dispatch_uid="brokers.signal_decision_reconciliation_tape")
def record_broker_reconciliation_event(sender, instance, created, **kwargs):
    if not created:
        return
    trade = instance.trade if isinstance(instance.trade, dict) else {}
    local_order_id = trade.get("algobot_order_id")
    if not local_order_id:
        return
    order = BrokerOrder.objects.select_related("user").filter(pk=local_order_id).first()
    if order is None:
        return
    routing = order.routing_context if isinstance(order.routing_context, dict) else {}
    prediction_id = routing.get("prediction_id") or routing.get("ai_prediction_id")
    prediction = None
    if prediction_id:
        from apps.ai_engine.models import Prediction
        prediction = Prediction.objects.filter(pk=prediction_id, user=order.user).first()
    correlation_id = f"prediction:{prediction.pk}" if prediction else f"broker-order:{order.pk}"
    from apps.ai_engine.decision_tape import record_signal_event
    record_signal_event(
        event_type="broker_reconciliation",
        status="matched" if instance.matched else "unmatched",
        correlation_id=correlation_id,
        user=order.user,
        prediction=prediction,
        decision=order.direction,
        reason="Broker reconciliation matched authoritative records" if instance.matched else "Broker reconciliation requires operator or provider-state follow-up",
        broker_order_id=str(order.broker_order_id or ""),
        payload={
            "trade_reconciliation_id": instance.pk,
            "local_broker_order_id": order.pk,
            "provider_state": str(trade.get("state") or trade.get("status") or "unknown"),
            "difference": instance.difference if isinstance(instance.difference, dict) else {},
            "repaired": bool(instance.repaired),
        },
    )
