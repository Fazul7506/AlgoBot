from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.brokers.exceptions import BrokerConnectionError
from apps.brokers.models import Broker, BrokerAccount, Order
from apps.brokers.services import ExecutionManagementSystem


class BrokerSubmissionClaimTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="broker-claim", password="test-password")
        self.broker = Broker.objects.create(name="Deriv", broker_type="deriv", status="active")
        self.account = BrokerAccount.objects.create(
            user=self.user, broker=self.broker, account_id="CR-CLAIM-2", currency="USD",
            status="active", credentials={"account_type": "demo"},
        )

    def create_order(self, status="queued", routing_context=None):
        return Order.objects.create(
            user=self.user, broker=self.broker, account=self.account,
            symbol="R_100", direction="buy", stake=Decimal("1"),
            status=status, client_order_id="claim-order-1", routing_context=routing_context or {},
        )

    def test_approved_broker_order_is_claimed_once(self):
        order = self.create_order(status="approved")
        claimed, should_submit = ExecutionManagementSystem._claim_for_submission(order.pk)
        self.assertTrue(should_submit)
        self.assertEqual(claimed.status, "submitted")
        self.assertIsNotNone(claimed.submitted_at)
        with self.assertRaises(BrokerConnectionError):
            ExecutionManagementSystem._claim_for_submission(order.pk)

    def test_queued_order_with_unknown_broker_state_cannot_be_resubmitted(self):
        order = self.create_order(routing_context={"reconciliation_required": True})
        with self.assertRaisesRegex(BrokerConnectionError, "reconcile"):
            ExecutionManagementSystem._claim_for_submission(order.pk)
