from types import SimpleNamespace

import numpy as np
from django.contrib.auth import get_user_model
from django.test import TestCase

from apps.ai_engine.decision_tape import record_order_event, record_signal_event
from apps.ai_engine.ensemble_predictor import EnsemblePredictor
from apps.ai_engine.models import Prediction, SignalDecisionEvent


class _ProbabilityModel:
    n_features_in_ = 2

    def __init__(self, probability):
        self.probability = probability

    def predict_proba(self, values):
        return np.asarray([[1.0 - self.probability, self.probability] for _ in values])


class IndependentPredictionHeadTests(TestCase):
    def test_head_only_inference_surfaces_advisory_outputs_without_trade_decision(self):
        from unittest.mock import patch
        from apps.ai_engine.services import InferenceService

        class HeadOnlyEnsemble:
            models = {}
            head_models = {"next_candle_direction": object()}

            def predict(self, vector):
                return {
                    "models_used": 0,
                    "prediction_heads": {
                        "next_candle_direction": {
                            "probability": 0.73, "direction": "UP", "advisory_only": True,
                        },
                    },
                    "prediction_heads_available": ["next_candle_direction"],
                }

        with patch.object(InferenceService, "_trained_ensemble", return_value=HeadOnlyEnsemble()):
            result = InferenceService().infer({}, symbol="R_100", timeframe="M1")
        self.assertEqual(result["direction"], "AVOID")
        self.assertEqual(result["models_used"], 0)
        self.assertEqual(result["source"], "advisory_prediction_heads_only")
        self.assertEqual(result["prediction_heads"]["next_candle_direction"]["probability"], 0.73)
        self.assertEqual(result["consensus"]["decision"], "AVOID")

    def test_prediction_heads_are_returned_separately_from_trade_consensus(self):
        predictor = EnsemblePredictor.__new__(EnsemblePredictor)
        predictor.symbol = "R_100"
        predictor.timeframe = "1m"
        predictor.models = {}
        predictor.head_models = {
            "next_tick_direction": _ProbabilityModel(0.72),
            "next_candle_direction": _ProbabilityModel(0.61),
            "short_horizon_reversal_probability": _ProbabilityModel(0.28),
        }
        result = predictor.predict(np.asarray([[0.1, 0.2]], dtype=float))
        self.assertEqual(result["models_used"], 0)
        self.assertEqual(set(result["prediction_heads_available"]), set(predictor.head_models))
        self.assertEqual(result["prediction_heads"]["next_tick_direction"]["direction"], "UP")
        self.assertEqual(result["prediction_heads"]["next_candle_direction"]["direction"], "UP")
        self.assertIsNone(result["prediction_heads"]["short_horizon_reversal_probability"]["direction"])
        self.assertTrue(all(item["advisory_only"] for item in result["prediction_heads"].values()))

    def test_global_model_registry_never_selects_an_advisory_head_as_primary(self):
        from apps.ai_engine.models import AIModel
        from apps.ai_engine.services import ModelRegistry

        primary = AIModel.objects.create(
            name="R_100-1m-random_forest", version="primary-1",
            algorithm="random_forest", framework="scikit-learn", status="champion",
            accuracy=0.62, metadata={"validation": {"promotion_score": 0.1}},
        )
        AIModel.objects.create(
            name="R_100-1m-rf", version="head-2", algorithm="rf",
            framework="scikit-learn", status="champion", accuracy=0.99,
            metadata={"target_head": "next_tick_direction", "execution_eligible": False},
        )
        self.assertEqual(ModelRegistry().champion().pk, primary.pk)

    def test_head_only_registry_loads_without_a_primary_consensus_champion(self):
        import tempfile
        from unittest.mock import patch
        import joblib
        from apps.ai_engine.models import AIModel

        model = AIModel.objects.create(
            name="R_100-1m-rf", version="head-1",
            algorithm="rf", framework="scikit-learn", status="champion",
            metadata={"target_head": "next_candle_direction", "artifact": "stored-head-artifact", "execution_eligible": False},
        )
        with tempfile.NamedTemporaryFile(suffix=".pkl") as artifact:
            joblib.dump(_FastEstimator(), artifact.name)
            with patch("apps.ai_engine.ensemble_predictor.download_verified_artifact", return_value=artifact.name):
                predictor = EnsemblePredictor("R_100", "M1")
        self.assertEqual(predictor.models, {})
        self.assertIn("next_candle_direction", predictor.head_models)


class SignalDecisionTapeTests(TestCase):
    def test_events_are_correlated_and_keep_execution_evidence(self):
        user = get_user_model().objects.create_user(username="tape-operator", password="test-password")
        event = record_signal_event(
            event_type="risk_gate", status="blocked", correlation_id="prediction:42",
            user=user, decision="BUY", reason="Shadow mode is active",
            execution_order_id="991", risk_assessment_id="73",
            payload={"risk_score": 81, "approved": False},
        )
        self.assertIsInstance(event, SignalDecisionEvent)
        stored = SignalDecisionEvent.objects.get(pk=event.pk)
        self.assertEqual(stored.correlation_id, "prediction:42")
        self.assertEqual(stored.status, "blocked")
        self.assertEqual(stored.execution_order_id, "991")
        self.assertEqual(stored.risk_assessment_id, "73")
        self.assertEqual(stored.payload["approved"], False)

    def test_execution_order_uses_ai_prediction_id_for_correlation(self):
        user = get_user_model().objects.create_user(username="tape-trader", password="test-password")
        prediction = Prediction.objects.create(
            user=user, symbol="R_100", timeframe="M1", prediction="BUY",
            probability=0.72, confidence=72, expected_return=0, risk_score=0.1,
        )
        order = SimpleNamespace(
            pk=991, user=user, symbol="R_100", direction="buy",
            validation_context={"ai_prediction_id": prediction.pk},
        )
        event = record_order_event(order, "execution_order_created", "created")
        self.assertEqual(event.correlation_id, f"prediction:{prediction.pk}")
        self.assertEqual(event.prediction_id, prediction.pk)
        self.assertEqual(event.execution_order_id, "991")

class _FastEstimator:
    def __init__(self, **kwargs):
        self.n_features_in_ = None
        self.classes_ = np.asarray([0, 1])

    def fit(self, values, labels):
        self.n_features_in_ = values.shape[1]
        return self

    def predict_proba(self, values):
        probability = 1.0 / (1.0 + np.exp(-4.0 * values[:, 0]))
        return np.column_stack((1.0 - probability, probability))


class IndependentHeadTrainingTests(TestCase):
    def test_heads_train_from_independent_feature_population_and_skip_missing_ticks(self):
        from unittest.mock import patch
        from apps.ai_engine.training import FEATURES, MarketModelTrainer
        from apps.ai_engine.training_dataset import FeatureDataset

        rng = np.random.default_rng(41)
        head_x = rng.normal(size=(360, len(FEATURES)))
        next_candle = (head_x[:, 0] > 0).astype(np.int8)
        reversal = (head_x[:, 1] > 0).astype(np.int8)
        dataset = FeatureDataset(
            X=head_x[:300], y=next_candle[:300], next_returns=np.ones(300) * 0.001,
            label_end_indices=np.arange(300), sample_start_indices=np.arange(300),
            metadata={"vertical_horizon_candles": 5},
            next_tick_y=np.full(360, np.nan),
            next_candle_y=next_candle,
            reversal_y=reversal,
            head_X=head_x,
        )
        with patch("sklearn.ensemble.RandomForestClassifier", _FastEstimator), patch(
            "apps.ai_engine.artifact_storage.upload_model_artifacts", return_value={"artifact": "test-artifact"}
        ):
            result = MarketModelTrainer()._train_prediction_heads("R_100", "1m", dataset)
        self.assertEqual(result["next_tick_direction"]["status"], "insufficient_data")
        self.assertEqual(result["next_candle_direction"]["status"], "completed")
        self.assertEqual(result["short_horizon_reversal_probability"]["status"], "completed")
        self.assertNotEqual(result["next_candle_direction"]["model_id"], result["short_horizon_reversal_probability"]["model_id"])

    def test_independent_heads_can_train_when_triple_barrier_consensus_is_insufficient(self):
        from unittest.mock import patch
        from apps.ai_engine.models import TrainingJob
        from apps.ai_engine.training import FEATURES, MarketModelTrainer
        from apps.ai_engine.training_dataset import FeatureDataset

        rng = np.random.default_rng(92)
        head_x = rng.normal(size=(360, len(FEATURES)))
        dataset = FeatureDataset(
            X=np.empty((0, len(FEATURES))), y=np.asarray([], dtype=np.int8),
            next_returns=np.asarray([], dtype=float),
            label_end_indices=np.asarray([], dtype=np.int64),
            sample_start_indices=np.asarray([], dtype=np.int64),
            metadata={"head_rows": 360},
            next_tick_y=np.full(360, np.nan),
            next_candle_y=(head_x[:, 0] > 0).astype(np.int8),
            reversal_y=(head_x[:, 1] > 0).astype(np.int8),
            head_X=head_x,
        )
        with patch("apps.ai_engine.training.build_direction_dataset", return_value=dataset), patch(
            "sklearn.ensemble.RandomForestClassifier", _FastEstimator
        ), patch("apps.ai_engine.artifact_storage.upload_model_artifacts", return_value={"artifact": "test-artifact"}):
            result = MarketModelTrainer().train_symbol("R_100", "M1", round_trip_cost_bps=8)
        self.assertEqual(result["primary_model_status"], "insufficient_triple_barrier_events")
        self.assertEqual(result["prediction_heads"]["next_candle_direction"]["status"], "completed")
        self.assertEqual(result["prediction_heads"]["short_horizon_reversal_probability"]["status"], "completed")
        self.assertEqual(TrainingJob.objects.filter(metrics__symbol="R_100", status="completed").count(), 1)
