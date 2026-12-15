from types import SimpleNamespace

from django.test import SimpleTestCase

from apps.ai_engine.services import ConsensusDecisionGate


class ConsensusDecisionGateTests(SimpleTestCase):
    def setUp(self):
        self.prediction = SimpleNamespace(
            prediction="BUY",
            confidence=82.0,
            payload={
                "consensus": {"decision": "BUY", "confidence": 82.0, "models_used": 2},
                "data_quality": {"healthy": True},
                "strategy_signal": {"bias": 0.8, "sample_count": 4},
                "price_action": {
                    "confluence_score": 0.8,
                    "chop_score": 0.2,
                    "mtf_alignment": 1,
                    "trend_score": 0.3,
                },
            },
        )

    def test_approves_only_when_model_strategy_and_market_data_agree(self):
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertTrue(approved)
        self.assertIn("gates approved", reason)

    def test_blocks_a_champion_with_measured_calibration_drift(self):
        self.prediction.payload["model_drift_status"] = "degraded"
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("drift is degraded", reason)

    def test_blocks_missing_or_unhealthy_market_data(self):
        self.prediction.payload["data_quality"] = {"healthy": False}
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("data quality", reason)

    def test_blocks_missing_strategy_confirmation(self):
        self.prediction.payload["strategy_signal"] = {"bias": 0, "sample_count": 0}
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("strategy confirmation", reason)

    def test_blocks_strategy_direction_conflict(self):
        self.prediction.payload["strategy_signal"] = {"bias": -0.8, "sample_count": 4}
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("conflicts", reason)

    def test_blocks_stale_or_unavailable_data_payload(self):
        self.prediction.payload.pop("data_quality")
        approved, reason = ConsensusDecisionGate().validate(self.prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("data quality", reason)
