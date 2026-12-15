import json
import unittest

from apps.market_data.management.commands.run_market_stream import Command


class _FakeWebSocket:
    def __init__(self):
        self.messages = []

    async def send(self, message):
        self.messages.append(json.loads(message))


class DerivMarketStreamSubscriptionTests(unittest.IsolatedAsyncioTestCase):
    async def test_reconciles_added_and_removed_symbols_by_provider_subscription_id(self):
        ws = _FakeWebSocket()
        subscribed = {"R_10", "1HZ10V"}
        subscription_ids = {"R_10": "sub-r10", "1HZ10V": "sub-1hz"}
        next_id = await Command().reconcile_subscriptions(
            ws, {"R_10", "R_25"}, subscribed, subscription_ids, 10
        )
        self.assertEqual(next_id, 12)
        self.assertEqual(ws.messages[0]["forget"], "sub-1hz")
        self.assertEqual(ws.messages[1]["ticks"], "R_25")
        self.assertEqual(subscribed, {"R_10", "R_25"})
        self.assertEqual(subscription_ids, {"R_10": "sub-r10"})

    async def test_rebuilds_tick_set_when_removed_subscription_has_no_provider_id(self):
        ws = _FakeWebSocket()
        subscribed = {"R_10", "R_25"}
        subscription_ids = {"R_10": "sub-r10"}
        await Command().reconcile_subscriptions(
            ws, {"R_10"}, subscribed, subscription_ids, 20
        )
        self.assertEqual(ws.messages[0]["forget_all"], "ticks")
        self.assertEqual(ws.messages[1]["ticks"], "R_10")
        self.assertEqual(subscribed, {"R_10"})
        self.assertEqual(subscription_ids, {})
