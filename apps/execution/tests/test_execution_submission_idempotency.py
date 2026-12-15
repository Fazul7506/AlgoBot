from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.brokers.models import Broker, BrokerAccount
from apps.brokers.exceptions import BrokerConnectionError
from apps.execution.constants import ORDER_STATUS_EXECUTED, ORDER_STATUS_QUEUED, ORDER_STATUS_SENT, ORDER_STATUS_VALIDATED
from apps.execution.engine import ExecutionEngine
from apps.execution.models import Order


class ExecutionSubmissionClaimTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="execution-claim", password="test-password")
        self.broker = Broker.objects.create(name="Deriv", broker_type="deriv", status="active")
        self.account = BrokerAccount.objects.create(
            user=self.user, broker=self.broker, account_id="CR-CLAIM-1", currency="USD",
            status="active", credentials={"account_type": "demo"},
        )

    def create_order(self, status=ORDER_STATUS_VALIDATED, validation_context=None):
        return Order.objects.create(
            user=self.user, broker_account=self.account, symbol="R_100",
            direction="buy", stake=Decimal("1"), status=status,
            validation_context=validation_context or {},
        )

    def test_validated_order_is_claimed_once(self):
        order = self.create_order()
        claimed, should_submit = ExecutionEngine._claim_for_submission(order.pk)
        self.assertTrue(should_submit)
        self.assertEqual(claimed.status, ORDER_STATUS_SENT)
        self.assertIsNotNone(claimed.submitted_at)
        with self.assertRaises(BrokerConnectionError):
            ExecutionEngine._claim_for_submission(order.pk)

    def test_queued_order_is_eligible_but_reconciliation_required_order_is_not(self):
        queued = self.create_order(status=ORDER_STATUS_QUEUED)
        claimed, should_submit = ExecutionEngine._claim_for_submission(queued.pk)
        self.assertTrue(should_submit)
        self.assertEqual(claimed.status, ORDER_STATUS_SENT)

        uncertain = self.create_order(
            status=ORDER_STATUS_QUEUED,
            validation_context={"reconciliation_required": True},
        )
        with self.assertRaisesRegex(BrokerConnectionError, "reconcile"):
            ExecutionEngine._claim_for_submission(uncertain.pk)

    def test_already_executed_order_is_returned_without_a_second_submission(self):
        order = self.create_order(status=ORDER_STATUS_EXECUTED)
        existing, should_submit = ExecutionEngine._claim_for_submission(order.pk)
        self.assertFalse(should_submit)
        self.assertEqual(existing.pk, order.pk)

class ExecutionReconciliationDecisionTapeTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="execution-reconcile-tape", password="test-password")
        self.broker = Broker.objects.create(name="Deriv", broker_type="deriv", status="active")
        self.account = BrokerAccount.objects.create(
            user=self.user, broker=self.broker, account_id="CR-RECON-TAPE", currency="USD",
            status="active", credentials={"account_type": "demo"},
        )

    def create_order(self, status=ORDER_STATUS_VALIDATED, validation_context=None):
        return Order.objects.create(
            user=self.user, broker_account=self.account, symbol="R_100",
            direction="buy", stake=Decimal("1"), status=status,
            validation_context=validation_context or {},
        )

    def test_authoritative_execution_reconciliation_is_added_to_decision_tape(self):
        from apps.ai_engine.models import Prediction, SignalDecisionEvent
        from apps.execution.reconciliation import reconcile_execution_event

        prediction = Prediction.objects.create(
            user=self.user, symbol="R_100", timeframe="M1", prediction="BUY",
            probability=0.7, confidence=70, expected_return=0, risk_score=0.1,
        )
        order = self.create_order(
            status=ORDER_STATUS_SENT,
            validation_context={"ai_prediction_id": prediction.pk},
        )
        order.broker_reference = "contract-123"
        order.save(update_fields=["broker_reference", "updated_at"])
        reconcile_execution_event(
            user=self.user,
            event={"contract_id": "contract-123", "status": "open", "buy_price": "1.0", "bid_price": "1.1", "profit": "0.1"},
        )
        event = SignalDecisionEvent.objects.get(
            event_type="execution_reconciliation", execution_order_id=str(order.pk),
        )
        self.assertEqual(event.correlation_id, f"prediction:{prediction.pk}")
        self.assertEqual(event.status, "reconciled")
