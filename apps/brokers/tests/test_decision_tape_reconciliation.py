from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.ai_engine.models import Prediction, SignalDecisionEvent
from apps.brokers.models import Broker, BrokerAccount, Order as BrokerOrder, TradeReconciliation


class BrokerReconciliationDecisionTapeTests(TestCase):
    def test_trade_reconciliation_record_is_added_to_prediction_tape(self):
        user = get_user_model().objects.create_user(username="broker-tape", password="test-password")
        broker = Broker.objects.create(name="Deriv", broker_type="deriv", status="active")
        account = BrokerAccount.objects.create(
            user=user, broker=broker, account_id="CR-TAPE-1", currency="USD",
            status="active", credentials={"account_type": "demo"},
        )
        prediction = Prediction.objects.create(
            user=user, symbol="R_100", timeframe="M1", prediction="BUY",
            probability=0.7, confidence=70, expected_return=0, risk_score=0.1,
        )
        order = BrokerOrder.objects.create(
            user=user, broker=broker, account=account, symbol="R_100",
            direction="buy", stake=Decimal("1"), status="pending",
            broker_order_id="provider-123", routing_context={"prediction_id": prediction.pk},
        )
        reconciliation = TradeReconciliation.objects.create(
            broker=broker,
            trade={"algobot_order_id": order.pk, "state": "unknown_timeout"},
            matched=False, difference={"order": "broker_response_unknown"}, repaired=False,
        )
        event = SignalDecisionEvent.objects.get(
            event_type="broker_reconciliation",
            payload__trade_reconciliation_id=reconciliation.pk,
        )
        self.assertEqual(event.correlation_id, f"prediction:{prediction.pk}")
        self.assertEqual(event.broker_order_id, "provider-123")
        self.assertEqual(event.status, "unmatched")
