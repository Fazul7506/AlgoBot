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
