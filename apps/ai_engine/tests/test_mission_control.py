from datetime import timedelta
from decimal import Decimal

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from apps.ai_engine.models import AIModel, MarketRegime, Prediction
from apps.market_data.models import MarketSymbol, Tick


class AIMissionControlTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_superuser(
            username="mission-admin", email="mission-admin@example.test", password="test-password-123",
        )
        self.symbol = MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )

    def test_snapshot_uses_only_persisted_broker_data_and_marks_missing_fields(self):
        now = timezone.now()
        Tick.objects.create(
            symbol=self.symbol, quote="100.25", bid="100.20", ask="100.30", spread="0.10",
            bid_ask_source="broker", epoch=int(now.timestamp()), received_at=now,
        )
        Prediction.objects.create(
            user=self.admin, symbol="R_10", timeframe="M1", prediction="BUY",
            probability=0.7, confidence=68.0, payload={}, created_at=now,
        )
        MarketRegime.objects.create(user=self.admin, symbol="R_10", regime="trending", confidence=0.8)
        AIModel.objects.create(
            name="R_10-M1-rf", version="1", algorithm="random_forest", status="champion",
            accuracy=0.61, metadata={},
        )
        self.client.force_login(self.admin)
        response = self.client.get(reverse("ai_mission_control_snapshot"))
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(payload["source"], "persisted_broker_observations")
        self.assertEqual(payload["live_count"], 1)
        market = payload["markets"][0]
        self.assertEqual(market["last_price"], "100.25")
        self.assertEqual(Decimal(market["spread"]), Decimal("0.10"))
        self.assertEqual(market["prediction"], "BUY")
        self.assertEqual(market["regime"], "trending")
        self.assertIsNone(market["anomaly"])
        self.assertEqual(payload["models"][0]["drift_status"], "not_measured")

    def test_stale_feed_and_stale_prediction_are_not_presented_as_live(self):
        old = timezone.now() - timedelta(minutes=5)
        Tick.objects.create(
            symbol=self.symbol, quote="100", epoch=int(old.timestamp()), received_at=old,
            bid_ask_source="unavailable",
        )
        stale_prediction = Prediction.objects.create(
            user=self.admin, symbol="R_10", timeframe="M1", prediction="SELL",
            probability=0.9, confidence=90.0, payload={},
        )
        Prediction.objects.filter(pk=stale_prediction.pk).update(created_at=old)
        self.client.force_login(self.admin)
        payload = self.client.get(reverse("ai_mission_control_snapshot")).json()
        market = payload["markets"][0]
        self.assertEqual(market["feed_state"], "STALE")
        self.assertIsNone(market["prediction"])
        self.assertIsNone(market["prediction_confidence"])
        self.assertIsNone(market["spread"])

    def test_predictions_are_scoped_to_the_authenticated_administrator(self):
        other_user = get_user_model().objects.create_user(username="other-admin", password="pw")
        Prediction.objects.create(
            user=other_user, symbol="R_10", timeframe="M1", prediction="BUY",
            probability=0.99, confidence=99.0, payload={},
        )
        self.client.force_login(self.admin)
        payload = self.client.get(reverse("ai_mission_control_snapshot")).json()
        self.assertIsNone(payload["markets"][0]["prediction"])

    def test_snapshot_is_superuser_only(self):
        self.client.force_login(get_user_model().objects.create_user(username="ordinary", password="pw"))
        response = self.client.get(reverse("ai_mission_control_snapshot"))
        self.assertEqual(response.status_code, 302)
