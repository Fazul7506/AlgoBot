from django.test import SimpleTestCase

from apps.ai_engine.data_pipeline import clean_candle_rows
from apps.ai_engine.services import (
    AnomalyDetectionService,
    MarketDataQualityService,
    MarketRegimeService,
    ConsensusDecisionGate,
    ExecutionQualityReviewService,
)
from types import SimpleNamespace


class TrainingCandleQualityTests(SimpleTestCase):
    def candle(self, epoch, *, open_price=100, high=102, low=99, close=101, volume=10):
        return {
            "epoch": epoch, "open": open_price, "high": high,
            "low": low, "close": close, "volume": volume,
            "source": "deriv_candles",
        }

    def test_keeps_valid_extreme_market_move_without_synthetic_clipping(self):
        rows = [
            self.candle(60),
            self.candle(120, open_price=101, high=180, low=100, close=175),
        ]
        cleaned, quality = clean_candle_rows(rows)
        self.assertEqual(len(cleaned), 2)
        self.assertEqual(cleaned[1]["high"], 180.0)
        self.assertEqual(quality["invalid_rows_discarded"], 0)

    def test_discards_structurally_invalid_and_non_finite_candles(self):
        rows = [
            self.candle(60),
            self.candle(120, open_price=100, high=98, low=99, close=101),
            self.candle(180, open_price=float("nan")),
            self.candle(240, volume=-1),
        ]
        cleaned, quality = clean_candle_rows(rows)
        self.assertEqual([row["epoch"] for row in cleaned], [60])
        self.assertEqual(quality["invalid_rows_discarded"], 3)

    def test_discards_duplicate_or_out_of_order_timestamps(self):
        rows = [self.candle(60), self.candle(60), self.candle(30), self.candle(120)]
        cleaned, quality = clean_candle_rows(rows)
        self.assertEqual([row["epoch"] for row in cleaned], [60, 120])
        self.assertEqual(quality["duplicate_timestamps_discarded"], 1)
        self.assertEqual(quality["invalid_rows_discarded"], 1)

    def test_missing_volume_is_preserved_as_unavailable_not_fabricated(self):
        row = self.candle(60, volume=None)
        cleaned, _ = clean_candle_rows([row])
        self.assertIsNone(cleaned[0]["volume"])


class TrainingRegimeAndAnomalyTests(SimpleTestCase):
    def test_regime_classifier_detects_volatility_expansion(self):
        result = MarketRegimeService().classify({
            "volatility_regime_ratio": 7.2,
            "rolling_volatility_5": 0.08,
            "rolling_volatility_20": 0.01,
            "trend_score": 0.1,
            "chop_score": 0.4,
            "mtf_alignment": 1,
        })
        self.assertEqual(result["regime"], "volatile")
        self.assertGreaterEqual(result["confidence"], 60)

    def test_anomaly_filter_flags_volatility_spike_and_data_quality_failure(self):
        service = AnomalyDetectionService()
        spike = service.inspect({"volatility_regime_ratio": 7.0}, {"healthy": True})
        stale = service.inspect({}, {"healthy": False, "issues": ["stale_candle_feed"]})
        self.assertTrue(spike["detected"])
        self.assertIn("short_term_volatility_expansion", spike["reasons"])
        self.assertTrue(stale["detected"])
        self.assertIn("stale_candle_feed", stale["reasons"])

    def test_data_quality_rejects_gapped_candle_windows(self):
        rows = []
        epoch = 1_800_000_000
        for index in range(60):
            if index == 30:
                epoch += 60
            rows.append({
                "open": 100, "high": 102, "low": 99, "close": 101,
                "epoch": epoch,
            })
            epoch += 60
        result = MarketDataQualityService().inspect(
            rows, timeframe="M1", now_epoch=epoch - 60
        )
        self.assertFalse(result["healthy"])
        self.assertIn("candle_gap_detected", result["issues"])

    def test_execution_gate_blocks_volatile_regime_and_anomaly(self):
        prediction = SimpleNamespace(
            prediction="BUY", confidence=82.0, payload={
                "consensus": {"decision": "BUY", "confidence": 82.0, "models_used": 2},
                "data_quality": {"healthy": True},
                "market_regime": {"regime": "volatile", "confidence": 90},
                "anomaly_check": {"detected": True, "reasons": ["short_term_volatility_expansion"]},
                "strategy_signal": {"bias": 0.8, "sample_count": 4},
                "price_action": {"confluence_score": 0.8, "chop_score": 0.2, "mtf_alignment": 1, "trend_score": 0.3},
            },
        )
        approved, reason = ConsensusDecisionGate().validate(prediction, "BUY")
        self.assertFalse(approved)
        self.assertIn("Volatility regime", reason)


class ExecutionQualityReviewTests(SimpleTestCase):
    def report(self, symbol, currency, direction, requested, executed, fees, status="filled"):
        order = SimpleNamespace(
            symbol=symbol,
            direction=direction,
            account=SimpleNamespace(currency=currency),
        )
        return SimpleNamespace(
            order=order, requested_price=requested, execution_price=executed,
            fees=fees, status=status,
        )

    def test_reports_adverse_slippage_by_side_and_keeps_currencies_separate(self):
        reports = [
            self.report("R_100", "USD", "buy", 100, 100.2, 0.15),
            self.report("R_100", "USD", "sell", 100, 99.8, 0.10),
            self.report("R_100", "KES", "buy", 100, 100.1, 2.0),
        ]
        result = ExecutionQualityReviewService.summarize_reports(reports)
        usd = next(row for row in result["groups"] if row["currency"] == "USD")
        kes = next(row for row in result["groups"] if row["currency"] == "KES")
        self.assertEqual(result["total_reports"], 3)
        self.assertEqual(usd["fill_count"], 2)
        self.assertAlmostEqual(usd["average_adverse_slippage_bps"], 20.0)
        self.assertEqual(usd["fees_total"], 0.25)
        self.assertAlmostEqual(kes["average_adverse_slippage_bps"], 10.0)
        self.assertEqual(kes["fees_total"], 2.0)

    def test_missing_prices_and_unconfirmed_statuses_are_not_treated_as_fills(self):
        reports = [
            self.report("R_50", "UNKNOWN", "buy", None, None, 0, status="submitted"),
        ]
        result = ExecutionQualityReviewService.summarize_reports(reports)
        self.assertEqual(result["unconfirmed_reports"], 1)
        self.assertEqual(result["unpriced_reports"], 1)
        self.assertIsNone(result["groups"][0]["average_adverse_slippage_bps"])
