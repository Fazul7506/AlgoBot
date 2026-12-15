from django.test import TestCase
from django.utils import timezone

from apps.ai_engine.models import AIModel, Prediction, PredictionOutcome
from apps.ai_engine.training import _feature_drift_baseline
from apps.ai_engine.training_dataset import MODEL_FEATURE_NAMES
from apps.ai_engine.tasks import check_model_degradation, compare_champion_challenger


class ModelGovernanceTests(TestCase):
    def make_model(self, *, name, status, score, brier=0.10, accuracy=0.60):
        return AIModel.objects.create(
            name=name, version="1.0", algorithm="random_forest", status=status,
            accuracy=accuracy, metadata={
                "validation": {
                    "promotion_score": score,
                    "brier_score": brier,
                    "accuracy": accuracy,
                }
            },
        )

    def test_champion_challenger_reports_comparison_without_promoting(self):
        champion = self.make_model(name="R_10-1m-random_forest", status="champion", score=0.40)
        challenger = self.make_model(name="R_10-1m-xgboost", status="active", score=0.55)
        result = compare_champion_challenger()
        self.assertEqual(result["status"], "compared")
        comparison = result["comparisons"][0]
        self.assertEqual(comparison["champion_id"], champion.pk)
        self.assertEqual(comparison["challenger_id"], challenger.pk)
        self.assertTrue(comparison["challenger_outperforms"])
        self.assertFalse(comparison["promotion_performed"])
        champion.refresh_from_db()
        challenger.refresh_from_db()
        self.assertEqual(champion.status, "champion")
        self.assertEqual(challenger.status, "active")

    def test_feature_population_drift_is_measured_and_persisted(self):
        import numpy as np
        model = self.make_model(name="R_10-1m-random_forest", status="champion", score=0.5)
        baseline_matrix = np.tile(np.linspace(-1.0, 1.0, 300).reshape(-1, 1), (1, len(MODEL_FEATURE_NAMES)))
        metadata = dict(model.metadata)
        metadata["feature_drift_baseline"] = _feature_drift_baseline(baseline_matrix)
        model.metadata = metadata
        model.save(update_fields=["metadata"])
        recent_features = {name: 100.0 for name in MODEL_FEATURE_NAMES}
        for _ in range(30):
            Prediction.objects.create(
                symbol="R_10", timeframe="1m", prediction="UP",
                probability=0.9, confidence=90,
                payload={"feature_values": recent_features},
            )
        from apps.ai_engine.tasks import check_feature_drift
        result = check_feature_drift()
        self.assertEqual(result["models_measured"], 1)
        self.assertEqual(result["degraded"][0]["status"], "degraded")
        model.refresh_from_db()
        self.assertEqual(model.metadata["feature_drift_status"], "degraded")
        self.assertEqual(model.metadata["drift_status"], "degraded")

    def test_model_drift_measurement_is_scheduled(self):
        from deriv_platform.celery import app
        scheduled = {
            entry.get("task") for entry in app.conf.beat_schedule.values()
        }
        self.assertIn("apps.ai_engine.tasks.check_model_degradation", scheduled)
        self.assertIn("apps.ai_engine.tasks.compare_champion_challenger", scheduled)
        self.assertIn("apps.ai_engine.tasks.check_feature_drift", scheduled)

    def test_calibration_drift_is_measured_and_persisted(self):
        model = self.make_model(name="R_10-1m-random_forest", status="champion", score=0.5, brier=0.05, accuracy=0.8)
        predictions, outcomes = [], []
        for index in range(30):
            prediction = Prediction.objects.create(
                symbol="R_10", timeframe="1m", prediction="UP",
                probability=0.9, confidence=90,
                payload={"model_id": model.pk, "model_version": model.version},
            )
            predictions.append(prediction)
            outcomes.append(PredictionOutcome(
                prediction=prediction, actual_direction="DOWN",
                actual_return=-0.01, correct=False, resolved_at=timezone.now(),
            ))
        PredictionOutcome.objects.bulk_create(outcomes)
        result = check_model_degradation()
        self.assertEqual(result["models_measured"], 1)
        self.assertEqual(result["models_with_degradation"], 1)
        model.refresh_from_db()
        self.assertEqual(model.metadata["drift_status"], "degraded")
        self.assertEqual(model.metadata["drift_measurement"]["sample_size"], 30)
        self.assertGreater(model.metadata["drift_measurement"]["measured_brier_score"], 0.05)
