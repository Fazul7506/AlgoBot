import numpy as np
from django.test import SimpleTestCase
from apps.ai_engine.validation import _trading_metrics, walk_forward_validate


class _ProbabilityClassifier:
    fit_sizes = []

    def fit(self, X, y):
        self.fit_sizes.append(len(X))
        self.probability = float(np.mean(y))
        return self

    def predict_proba(self, X):
        p = np.full(len(X), self.probability)
        return np.column_stack((1 - p, p))


class QuantValidationTests(SimpleTestCase):
    def test_round_trip_cost_is_deducted_from_expectancy(self):
        result = _trading_metrics(np.array([1, 1]), np.array([1, 1]), np.array([0.001, 0.001]), 15)
        self.assertAlmostEqual(result["gross_expectancy"], 0.001)
        self.assertAlmostEqual(result["expectancy"], -0.0005)

    def test_walk_forward_purges_training_labels_that_overlap_test_window(self):
        n = 240
        X = np.arange(n, dtype=float).reshape(-1, 1)
        y = np.tile(np.array([0, 1]), n // 2)
        returns = np.full(n, 0.01)
        starts = np.arange(n) * 6
        ends = starts + 5
        _ProbabilityClassifier.fit_sizes = []
        result = walk_forward_validate(
            _ProbabilityClassifier, X, y, returns, folds=2,
            label_end_indices=ends, sample_start_indices=starts,
            cost_bps=2, min_probability=0.50,
        )
        self.assertTrue(result["folds"])
        self.assertTrue(all(size < 200 for size in _ProbabilityClassifier.fit_sizes))
        self.assertEqual(result["aggregate"]["round_trip_cost_bps"], 2.0)
        self.assertIn("expected_calibration_error", result["aggregate"])

    def test_lower_barrier_short_return_is_positive_for_short_prediction(self):
        result = _trading_metrics(
            np.array([0]), np.array([0]), np.array([-0.01]), cost_bps=5,
        )
        self.assertAlmostEqual(result["gross_expectancy"], 0.01)
        self.assertAlmostEqual(result["expectancy"], 0.0095)

    def test_calibration_split_purges_training_labels_crossing_calibration_start(self):
        from apps.ai_engine.validation import purged_calibration_split

        starts = np.arange(300, dtype=np.int64) * 10
        ends = starts + 5
        training, calibration = purged_calibration_split(
            np.arange(300), starts, ends, fraction=0.20,
            min_calibration=25, min_training=75,
        )
        self.assertLess(int(ends[training].max()), int(starts[calibration].min()))
        self.assertGreaterEqual(len(calibration), 25)
        for left, right in zip(calibration[:-1], calibration[1:]):
            self.assertGreaterEqual(int(starts[right]), int(ends[left]))

class MarketDataQualityTests(SimpleTestCase):
    def test_rejects_invalid_ohlc_and_non_monotonic_timestamps(self):
        from apps.ai_engine.services import MarketDataQualityService
        rows = [
            {"open": 10, "high": 9, "low": 8, "close": 9, "epoch": 1000},
            {"open": 10, "high": 12, "low": 8, "close": 11, "epoch": 999},
        ] * 30
        result = MarketDataQualityService().inspect(rows, "M1", now_epoch=1000)
        self.assertFalse(result["healthy"])
        self.assertIn("invalid_ohlc_relationship", result["issues"])
        self.assertIn("non_monotonic_candle_timestamps", result["issues"])

    def test_rejects_stale_candle_feed(self):
        from apps.ai_engine.services import MarketDataQualityService
        rows = [
            {"open": 10, "high": 12, "low": 9, "close": 11, "epoch": 1000 + i * 60}
            for i in range(60)
        ]
        result = MarketDataQualityService().inspect(rows, "M1", now_epoch=1000 + 59 * 60 + 1000)
        self.assertFalse(result["healthy"])
        self.assertIn("stale_candle_feed", result["issues"])

    def test_accepts_valid_fresh_candle_window(self):
        from apps.ai_engine.services import MarketDataQualityService
        rows = [
            {"open": 10, "high": 12, "low": 9, "close": 11, "epoch": 1000 + i * 60}
            for i in range(60)
        ]
        result = MarketDataQualityService().inspect(rows, "M1", now_epoch=1000 + 59 * 60 + 30)
        self.assertTrue(result["healthy"], result["issues"])
