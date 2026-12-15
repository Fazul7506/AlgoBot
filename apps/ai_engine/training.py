from __future__ import annotations

import logging
import math
import os
import tempfile
from pathlib import Path
from typing import Any

import numpy as np
from django.db import transaction
from django.utils import timezone

from .models import AIModel, ModelVersion, TrainingJob
from .training_dataset import build_direction_dataset, MODEL_FEATURE_NAMES
from .validation import walk_forward_validate, purged_calibration_split
from .candlestick_features import FEATURE_NAMES
from .artifact_storage import upload_model_artifacts, schema_document

logger = logging.getLogger(__name__)
FEATURES = tuple(MODEL_FEATURE_NAMES)
TIMEFRAME_ALIASES = {"M1": "1m", "M2": "2m", "M5": "5m", "M10": "10m", "M15": "15m", "M30": "30m", "H1": "1h", "H4": "4h", "D1": "1d"}



class CalibratedProbabilityModel:
    """Pickle-safe estimator wrapper with a chronological Platt calibrator."""

    def __init__(self, estimator, calibrator):
        self.estimator = estimator
        self.calibrator = calibrator

    def predict_proba(self, X):
        raw = self.estimator.predict_proba(X)[:, 1]
        calibrated = self.calibrator.predict_proba(raw.reshape(-1, 1))[:, 1]
        return np.column_stack((1.0 - calibrated, calibrated))

    def predict(self, X):
        return (self.predict_proba(X)[:, 1] >= 0.5).astype(int)


def normalize_accuracy_floor(value: Any) -> float:
    """Normalize percentage or fractional accuracy input to a safe fraction."""
    try:
        normalized = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError("Diagnostic accuracy floor must be a number between 50% and 60%") from exc
    if normalized > 1.0:
        normalized /= 100.0
    if not math.isfinite(normalized) or not 0.50 <= normalized <= 0.60:
        raise ValueError("Diagnostic accuracy floor must be between 50% and 60%")
    return normalized


def normalize_timeframe(timeframe: str) -> str:
    value = str(timeframe or "M1").strip()
    canonical = TIMEFRAME_ALIASES.get(value.upper(), value.lower())
    if canonical not in {"1s", "5s", "15s", "30s", "1m", "2m", "5m", "10m", "15m", "30m", "1h", "4h", "1d"}:
        raise ValueError(f"Unsupported candle timeframe: {timeframe}")
    return canonical



def _atomic_dump(model: Any, path: Path) -> None:
    import joblib
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False) as handle:
        tmp = Path(handle.name)
    try:
        joblib.dump(model, tmp)
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            tmp.unlink()


def _feature_drift_baseline(X: np.ndarray) -> dict[str, Any]:
    """Persist training-time feature distributions for later population-drift checks."""
    values = np.asarray(X, dtype=np.float64)
    if values.ndim != 2 or values.shape[1] != len(FEATURES):
        raise ValueError("Training feature matrix does not match the canonical feature contract")
    distributions = {}
    for index, name in enumerate(FEATURES):
        column = values[:, index]
        column = column[np.isfinite(column)]
        if len(column) < 30:
            continue
        edges = np.unique(np.quantile(column, np.linspace(0.0, 1.0, 11)))
        if len(edges) < 2:
            spread = max(abs(float(edges[0])) * 1e-6, 1e-9)
            edges = np.asarray([float(edges[0]) - spread, float(edges[0]) + spread])
        counts, edges = np.histogram(column, bins=edges)
        total = int(counts.sum())
        if total < 30:
            continue
        distributions[name] = {
            "edges": [float(value) for value in edges],
            "proportions": [float(value / total) for value in counts],
            "mean": float(np.mean(column)),
            "std": float(np.std(column)),
            "sample_count": int(len(column)),
        }
    return {
        "feature_names": list(distributions),
        "sample_count": int(values.shape[0]),
        "method": "training_decile_population_stability_index",
        "distributions": distributions,
    }


def _candidate_factories():
    from sklearn.ensemble import RandomForestClassifier
    candidates = [("rf", lambda: RandomForestClassifier(n_estimators=300, max_depth=10, min_samples_leaf=3, random_state=42, n_jobs=-1, class_weight="balanced"))]
    try:
        from xgboost import XGBClassifier
        candidates.append(("xgb", lambda: XGBClassifier(n_estimators=300, max_depth=5, learning_rate=0.05, subsample=0.9, colsample_bytree=0.9, eval_metric="logloss", random_state=42, n_jobs=2)))
    except Exception:
        logger.info("XGBoost unavailable; continuing with RF")
    try:
        from lightgbm import LGBMClassifier
        candidates.append(("lgb", lambda: LGBMClassifier(n_estimators=300, max_depth=7, learning_rate=0.05, subsample=0.9, colsample_bytree=0.9, random_state=42, verbosity=-1)))
    except Exception:
        logger.info("LightGBM unavailable; continuing with RF/XGB")
    return candidates


class MarketModelTrainer:
    """Train, walk-forward validate, and promote broker-independent models."""

    def train_symbol(self, symbol: str, timeframe: str = "M1", min_accuracy: float = 0.52, round_trip_cost_bps: float = 0.0) -> dict[str, Any]:
        timeframe = normalize_timeframe(timeframe)
        min_accuracy = normalize_accuracy_floor(min_accuracy)
        if not np.isfinite(round_trip_cost_bps) or round_trip_cost_bps <= 0:
            raise ValueError("A positive administrator-supplied round-trip cost estimate is required for promotion-grade training")
        dataset = build_direction_dataset(symbol, timeframe)
        X, y, returns = dataset.X, dataset.y, dataset.next_returns
        if len(X) < 200 or len(np.unique(y)) < 2:
            raise ValueError(f"Training data for {symbol}/{timeframe} is insufficient for validation")

        candidates = _candidate_factories()
        results = []
        for algorithm, factory in candidates:
            validation = walk_forward_validate(factory, X, y, returns, folds=5, label_end_indices=dataset.label_end_indices, sample_start_indices=dataset.sample_start_indices, cost_bps=round_trip_cost_bps, min_probability=0.55)
            aggregate = validation["aggregate"]
            if aggregate["accuracy"] < min_accuracy or aggregate["expectancy"] <= 0 or aggregate["coverage"] < 0.05:
                logger.info("Candidate failed accuracy gate", extra={"symbol": symbol, "algorithm": algorithm, "accuracy": aggregate["accuracy"]})
                continue
            score = (aggregate["expectancy"] * 0.35) + (aggregate["sharpe"] * 0.20) + (min(aggregate["profit_factor"], 5.0) / 5.0 * 0.15) + (aggregate["accuracy"] * 0.10) + (aggregate["f1"] * 0.05) + (aggregate["coverage"] * 0.05) + ((1.0 - min(aggregate.get("expected_calibration_error", 1.0), 1.0)) * 0.10)
            results.append((algorithm, factory, validation, float(score)))

        if not results:
            raise ValueError(f"No model passed walk-forward validation for {symbol}/{timeframe}")

        best_algorithm, best_factory, best_validation, best_score = max(results, key=lambda item: item[3])
        if best_validation["aggregate"]["expectancy"] <= 0 and best_validation["aggregate"]["total_return"] <= 0:
            raise ValueError(f"No profitable candidate passed validation for {symbol}/{timeframe}")

        model_dir = Path(tempfile.mkdtemp(prefix="algobot-model-training-"))
        with transaction.atomic():
            job = TrainingJob.objects.create(status="running", started_at=timezone.now())
            # Fit the deployable estimator on the earlier observations and
            # calibrate probabilities on a strictly later, held-out slice.
            from sklearn.linear_model import LogisticRegression
            all_indices = np.arange(len(X), dtype=np.int64)
            base_indices, calibration_indices = purged_calibration_split(
                all_indices, dataset.sample_start_indices, dataset.label_end_indices,
                fraction=0.20, min_calibration=25, min_training=100,
            )
            if len(np.unique(y[base_indices])) < 2 or len(np.unique(y[calibration_indices])) < 2:
                raise ValueError("Insufficient class diversity in purged chronological calibration data")
            estimator = best_factory()
            estimator.fit(X[base_indices], y[base_indices])
            calibration_raw = estimator.predict_proba(X[calibration_indices])[:, 1]
            calibrator = LogisticRegression(solver="lbfgs", random_state=42)
            calibrator.fit(calibration_raw.reshape(-1, 1), y[calibration_indices])
            model = CalibratedProbabilityModel(estimator, calibrator)
            version = timezone.now().strftime("%Y%m%d%H%M%S")
            path = model_dir / f"{symbol}_{timeframe}_{best_algorithm}_{version}.pkl"
            _atomic_dump(model, path)
            aggregate = best_validation["aggregate"]
            metrics = {
                "accuracy": aggregate["accuracy"], "precision": aggregate["precision"], "recall": aggregate["recall"],
                "f1": aggregate["f1"], "auc": aggregate["auc"], "expectancy": aggregate["expectancy"],
                "win_rate": aggregate["win_rate"], "profit_factor": aggregate["profit_factor"], "max_drawdown": aggregate["max_drawdown"],
                "sharpe": aggregate["sharpe"], "sortino": aggregate["sortino"], "total_return": aggregate["total_return"],
                "samples": int(len(X)), "feature_count": len(FEATURES), "feature_set": list(FEATURES),
                "walk_forward_folds": best_validation["folds"], "promotion_score": best_score,
                "round_trip_cost_bps": float(round_trip_cost_bps),
                "brier_score": aggregate.get("brier_score"), "log_loss": aggregate.get("log_loss"),
                "expected_calibration_error": aggregate.get("expected_calibration_error"),
                "coverage": aggregate.get("coverage"),
            }
            name = f"{symbol}-{timeframe}-{best_algorithm}"
            model_metadata = {
                "features": list(FEATURES),
                "feature_schema": schema_document(FEATURES),
                "feature_drift_baseline": _feature_drift_baseline(X),
                "validation": metrics,
                "dataset": dataset.metadata,
                "knowledge_source": "canonical_market_data_and_prediction_outcomes",
                "training_target": "triple_barrier_first_touch_direction",
                "cost_assumption": {"round_trip_bps": float(round_trip_cost_bps), "source": "administrator_supplied_estimate", "broker_verified": False},
                "probability_calibration": "chronological_platt_scaling_holdout",
                "selection": "walk_forward_champion_challenger",
            }
            stored = upload_model_artifacts(
                path, model_metadata,
                f"{symbol}_{timeframe}_{best_algorithm}_{version}",
            )
            path.unlink(missing_ok=True)
            metadata = {**model_metadata, **stored}
            framework = {"rf": "scikit-learn", "xgb": "xgboost", "lgb": "lightgbm"}[best_algorithm]
            ai_model = AIModel.objects.create(name=name, version=version, algorithm=best_algorithm, framework=framework, status="experimental", accuracy=metrics["accuracy"], precision=metrics["precision"], recall=metrics["recall"], f1_score=metrics["f1"], auc=metrics["auc"], metadata=metadata)
            ModelVersion.objects.create(model=ai_model, version=version, training_dataset=f"market_data:{symbol}:{timeframe}", feature_set={"features": list(FEATURES), "provenance": dataset.metadata}, hyperparameters={"algorithm": best_algorithm, "selection_score": best_score})

            # Compare against the current champion for this symbol/timeframe,
            # regardless of algorithm. A newly seen algorithm must not displace
            # a stronger champion merely because it has no same-algorithm history.
            previous = AIModel.objects.filter(
                name__startswith=f"{symbol}-{timeframe}-",
                status="champion",
            ).exclude(pk=ai_model.pk).order_by("-created_at").first()
            previous_score = (
                float((previous.metadata or {}).get("validation", {}).get("promotion_score", float("-inf")))
                if previous else float("-inf")
            )
            promoted = previous is None or best_score > previous_score
            if promoted:
                AIModel.objects.filter(name__startswith=f"{symbol}-{timeframe}-", status="champion").update(status="active")
                ai_model.status = "champion"
                ai_model.save(update_fields=["status"])
            else:
                ai_model.status = "active"
                ai_model.save(update_fields=["status"])

            job.model = ai_model
            job.status = "completed"
            job.completed_at = timezone.now()
            job.duration = (job.completed_at - job.started_at).total_seconds()
            job.metrics = {"symbol": symbol, "timeframe": timeframe, "algorithm": best_algorithm, "promoted": promoted, **metrics, "dataset": dataset.metadata}
            job.save(update_fields=["model", "status", "completed_at", "duration", "metrics"])
        return job.metrics

    def train_active_symbols(self, timeframe: str = "M1", min_accuracy: float = 0.52, round_trip_cost_bps: float = 0.0) -> dict[str, Any]:
        from apps.market_data.services import MarketDataService
        timeframe = normalize_timeframe(timeframe)
        results = {}
        for symbol in MarketDataService.symbols.catalogue(
            active=True, tradable=True
        ).values_list("symbol", flat=True):
            try:
                results[symbol] = self.train_symbol(symbol, timeframe, min_accuracy, round_trip_cost_bps)
            except Exception as exc:
                logger.warning("AI training skipped", extra={"symbol": symbol, "timeframe": timeframe, "error": str(exc)})
                results[symbol] = {"status": "skipped", "error": str(exc)}
        return results

def rollback_champion_model(symbol: str, timeframe: str = "M1") -> dict[str, Any]:
    """Restore the strongest previously validated active model without retraining."""
    from django.db import transaction

    timeframe = normalize_timeframe(timeframe)
    prefix = f"{symbol}-{timeframe}-"
    with transaction.atomic():
        current = AIModel.objects.select_for_update().filter(
            name__startswith=prefix, status="champion"
        ).order_by("-created_at").first()
        candidates = list(
            AIModel.objects.select_for_update().filter(
                name__startswith=prefix, status="active"
            ).order_by("-created_at")
        )
        safe_candidates = []
        for candidate in candidates:
            validation = (candidate.metadata or {}).get("validation", {})
            try:
                score = float(validation.get("promotion_score", float("-inf")))
                accuracy = float(validation.get("accuracy", 0.0))
                expectancy = float(validation.get("expectancy", 0.0))
                total_return = float(validation.get("total_return", 0.0))
            except (TypeError, ValueError):
                continue
            if (
                np.isfinite(score) and np.isfinite(accuracy)
                and np.isfinite(expectancy) and np.isfinite(total_return)
                and accuracy >= 0.52 and (expectancy > 0 or total_return > 0)
            ):
                safe_candidates.append((score, candidate))
        if not safe_candidates:
            return {
                "status": "rollback_unavailable",
                "symbol": symbol,
                "timeframe": timeframe,
                "current_champion_id": current.pk if current else None,
                "reason": "no_active_model_passed_persisted_validation_gates",
            }
        _, replacement = max(safe_candidates, key=lambda item: item[0])
        if current:
            current.status = "active"
            current.save(update_fields=["status"])
        replacement.status = "champion"
        replacement.save(update_fields=["status"])
        return {
            "status": "rolled_back",
            "symbol": symbol,
            "timeframe": timeframe,
            "previous_champion_id": current.pk if current else None,
            "champion_id": replacement.pk,
            "model_version": replacement.version,
            "algorithm": replacement.algorithm,
            "promotion_score": float(
                (replacement.metadata or {}).get("validation", {}).get("promotion_score", 0.0)
            ),
        }

