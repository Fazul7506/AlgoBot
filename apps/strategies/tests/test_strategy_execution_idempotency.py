from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.strategies.services import StrategyExecutionService


class StrategyExecutionIdempotencyKeyTests(SimpleTestCase):
    def test_same_market_event_produces_same_key(self):
        config = SimpleNamespace(pk=71)
        service = StrategyExecutionService()
        first = service._strategy_client_request_id(config, "BUY", {"epoch": 1797361200})
        second = service._strategy_client_request_id(config, "BUY", {"epoch": 1797361200})
        self.assertEqual(first, second)
        self.assertEqual(first, "strategy-71-1797361200")

    def test_new_market_event_produces_new_key(self):
        config = SimpleNamespace(pk=71)
        service = StrategyExecutionService()
        first = service._strategy_client_request_id(config, "BUY", {"epoch": 1797361200})
        second = service._strategy_client_request_id(config, "BUY", {"epoch": 1797361260})
        self.assertNotEqual(first, second)
        opposite_signal_same_event = service._strategy_client_request_id(config, "SELL", {"epoch": 1797361200})
        self.assertEqual(first, opposite_signal_same_event)

    def test_missing_market_event_time_fails_closed(self):
        config = SimpleNamespace(pk=71)
        self.assertEqual(StrategyExecutionService._strategy_client_request_id(config, "BUY", {}), "")
