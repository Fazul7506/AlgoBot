from datetime import timedelta
import os
import math

from django.utils import timezone

from apps.core.job_queue import job_task

from apps.market_data.constants import TIMEFRAMES
from apps.market_data.research_data import ResearchDataService
from .data_pipeline import AIDataPipeline
from .models import Prediction, PredictionOutcome
def _combined_drift_status(*statuses):
    normalized = {str(value or "not_measured").lower() for value in statuses}
    if "degraded" in normalized:
        return "degraded"
    if "warning" in normalized:
        return "warning"
    if "stable" in normalized:
        return "stable"
    return "not_measured"


from .services import (
    AnomalyDetectionService,
    EnsembleService,
    FeatureEngineeringService,
    HyperparameterOptimizationService,
    PredictionService,
)
from .training_dataset import _timeframe_storage_aliases


@job_task
def refresh_ai_data(timeframe="M1", lookback_hours=168):
    return AIDataPipeline().training_summary(timeframe, lookback_hours)


@job_task
def check_ai_data_health(timeframe="M1"):
    import logging

    logger = logging.getLogger(__name__)
    results = AIDataPipeline().health(timeframe)
    for item in results:
        if not item.get("ready") or item.get("ticks_last_hour", 0) == 0:
            logger.warning(
                "ai.market_data_degraded",
                extra={
                    "symbol": item.get("symbol"),
                    "timeframe": timeframe,
                    "candles_last_hour": item.get("candles_last_hour", 0),
                    "ticks_last_hour": item.get("ticks_last_hour", 0),
                    "latest_candle_epoch": item.get("latest_candle_epoch"),
                },
            )
    return results


@job_task
def generate_features(symbol, timeframe="M1", context=None):
    return FeatureEngineeringService().build_features(symbol, timeframe, context or {})


@job_task
def refresh_prediction(symbol, timeframe="M1", context=None):
    return PredictionService().predict(symbol, timeframe, context or {}).id


@job_task
def resolve_prediction_outcomes(timeframe="M1", horizon_candles=1, batch_size=500):
    """Label matured predictions using the next persisted canonical candle.

    Historical validation reads only broker-ingested ``market_data.Candle``
    rows. The timeframe is normalized before both the maturity cutoff and the
    candle query so aliases such as M1/H1 cannot diverge from stored rows.
    """
    research_data = ResearchDataService()
    canonical_timeframe = research_data.timeframe(timeframe)
    if canonical_timeframe == "tick":
        raise ValueError("Prediction outcomes require a candle timeframe, not tick mode")

    seconds = max(1, int(TIMEFRAMES[canonical_timeframe]))
    cutoff = timezone.now() - timedelta(seconds=seconds * max(1, int(horizon_candles)))
    pending = Prediction.objects.filter(
        timeframe__in=_timeframe_storage_aliases(canonical_timeframe),
        created_at__lte=cutoff,
    ).exclude(outcome__isnull=False).order_by("created_at")[:batch_size]
    resolved = 0
    skipped = 0

    for prediction in pending:
        try:
            market = research_data.market(prediction.symbol)
            future = research_data.next_candles(
                market.symbol,
                canonical_timeframe,
                after_epoch=int(prediction.created_at.timestamp()),
                limit=max(1, int(horizon_candles)),
            )
        except ValueError:
            skipped += 1
            continue

        if len(future) < horizon_candles:
            skipped += 1
            continue

        first = future[0]
        last = future[-1]
        try:
            base_close = float(prediction.payload.get("reference_price", first["open"]))
        except (TypeError, ValueError):
            base_close = float(first["open"])
        actual_close = float(last["close"])
        actual_return = (actual_close - base_close) / base_close if base_close else 0.0
        actual_direction = "UP" if actual_return > 0 else "DOWN" if actual_return < 0 else "FLAT"
        predicted = str(prediction.prediction).upper()
        predicted_direction = "UP" if predicted in {"BUY", "LONG", "UP"} else "DOWN" if predicted in {"SELL", "SHORT", "DOWN"} else "FLAT"

        PredictionOutcome.objects.update_or_create(
            prediction=prediction,
            defaults={
                "actual_direction": actual_direction,
                "actual_return": actual_return,
                "correct": predicted_direction == actual_direction,
                "horizon_candles": horizon_candles,
                "resolved_at": timezone.now(),
                "details": {
                    "reference_price": base_close,
                    "close": actual_close,
                    "predicted_direction": predicted_direction,
                    "model_id": (prediction.payload or {}).get("model_id"),
                    "model_version": (prediction.payload or {}).get("model_version"),
                    "model_algorithm": (prediction.payload or {}).get("model_algorithm"),
                    "evaluation_horizon_candles": horizon_candles,
                },
            },
        )
        resolved += 1

    return {"status": "resolved", "resolved": resolved, "skipped": skipped, "timeframe": canonical_timeframe, "horizon_candles": horizon_candles}


@job_task
def optimize_hyperparameters(algorithm, search="random_search"):
    return HyperparameterOptimizationService().optimize(algorithm, search)


@job_task
def recalculate_ensemble(predictions):
    return EnsembleService().combine(predictions)


@job_task
def scan_anomalies(symbol, features):
    obj = AnomalyDetectionService().scan(symbol, features)
    return obj.id if obj else None




@job_task
def compare_champion_challenger():
    """Compare persisted champions with active challengers; never auto-promote."""
    from collections import defaultdict
    from .models import AIModel

    grouped = defaultdict(list)
    for model in AIModel.objects.filter(status__in=("champion", "active", "experimental")).order_by("-created_at"):
        parts = str(model.name or "").rsplit("-", 2)
        if len(parts) != 3:
            continue
        symbol, timeframe, _algorithm = parts
        target_head = str((model.metadata or {}).get("target_head") or "triple_barrier_consensus")
        try:
            score = float((model.metadata or {}).get("validation", {})["promotion_score"])
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
        if math.isfinite(score):
            grouped[(symbol, timeframe, target_head)].append((model, score))

    comparisons = []
    for (symbol, timeframe, target_head), candidates in sorted(grouped.items()):
        champions = [item for item in candidates if item[0].status == "champion"]
        challengers = [item for item in candidates if item[0].status in {"active", "experimental"}]
        if not champions or not challengers:
            continue
        champion = max(champions, key=lambda item: item[1])
        challenger = max(challengers, key=lambda item: item[1])
        comparisons.append({
            "symbol": symbol, "timeframe": timeframe, "target_head": target_head,
            "champion_id": champion[0].pk, "champion_version": champion[0].version,
            "champion_score": champion[1], "challenger_id": challenger[0].pk,
            "challenger_version": challenger[0].version, "challenger_score": challenger[1],
            "score_delta": challenger[1] - champion[1],
            "challenger_outperforms": challenger[1] > champion[1],
            "promotion_performed": False,
        })
    return {
        "status": "compared" if comparisons else "no_comparable_models",
        "comparisons": comparisons,
        "promotion_policy": "shadow_comparison_only_operator_review_required",
    }


@job_task
def ingest_market_sentiment():
    from .external_signals import ingest_rss_sentiment
    return ingest_rss_sentiment()


@job_task
def ingest_orderbook_depth():
    from .external_signals import ingest_orderbook_snapshots
    return ingest_orderbook_snapshots()

@job_task
def rollback_champion_model(symbol, timeframe="M1"):
    """Explicit operator-triggered rollback to the best persisted validated model."""
    from .training import rollback_champion_model as rollback

    return rollback(symbol=symbol, timeframe=timeframe)



@job_task
def process_closed_candle(symbol, timeframe="1m", epoch=None):
    """Build features and a non-executing AI recommendation from a closed live candle."""
    import logging
    from django.core.cache import cache
    from apps.market_data.models import Candle
    from .services import PredictionService, RecommendationService

    logger = logging.getLogger(__name__)
    canonical_timeframe = str(timeframe or "1m").lower()
    if canonical_timeframe != "1m" or epoch is None:
        return {"status": "unsupported_candle_event", "symbol": symbol, "timeframe": canonical_timeframe}
    try:
        target_epoch = int(epoch)
    except (TypeError, ValueError):
        return {"status": "invalid_candle_epoch"}
    lock_key = f"ai:closed-candle:{symbol}:{canonical_timeframe}:{target_epoch}"
    if not cache.add(lock_key, "processing", timeout=300):
        return {"status": "duplicate_candle_event", "symbol": symbol, "epoch": target_epoch}
    try:
        rows = list(
            Candle.objects.filter(
                symbol__symbol=symbol,
                timeframe=canonical_timeframe,
                source="tick_stream",
                epoch__lte=target_epoch,
            ).order_by("-epoch").values(
                "open", "high", "low", "close", "volume", "epoch"
            )[:60]
        )
        rows.reverse()
        if len(rows) < 60:
            cache.set(lock_key, "insufficient_history", timeout=6 * 60 * 60)
            return {
                "status": "insufficient_history",
                "symbol": symbol,
                "timeframe": canonical_timeframe,
                "available_candles": len(rows),
                "required_candles": 60,
            }
        latest = rows[-1]
        context = {
            "candles": rows,
            "market_data": {
                "open": latest["open"],
                "high": latest["high"],
                "low": latest["low"],
                "close": latest["close"],
                "volume": latest["volume"],
            },
        }
        prediction = PredictionService().predict(symbol, canonical_timeframe, context)
        recommendation = RecommendationService().recommend(symbol, prediction)
        cache.set(lock_key, "completed", timeout=6 * 60 * 60)
        return {
            "status": "completed",
            "symbol": symbol,
            "timeframe": canonical_timeframe,
            "epoch": target_epoch,
            "prediction_id": prediction.pk,
            "model_version": (prediction.payload or {}).get("model_version"),
            "recommendation_id": recommendation.pk,
            "recommendation": recommendation.recommendation,
        }
    except Exception:
        cache.delete(lock_key)
        logger.exception(
            "ai.closed_candle_processing_failed",
            extra={"symbol": symbol, "timeframe": canonical_timeframe, "epoch": target_epoch},
        )
        raise


@job_task
def check_model_degradation(minimum_samples=30, batch_size=2000):
    """Measure rolling accuracy and Brier drift against each model's held-out baseline."""
    import logging
    import math
    from collections import defaultdict
    from django.db import transaction
    from .models import AIModel

    logger = logging.getLogger(__name__)
    outcomes = PredictionOutcome.objects.filter(
        resolved_at__isnull=False, correct__isnull=False,
    ).select_related("prediction").order_by("-resolved_at")[:max(1, min(int(batch_size), 10000))]
    grouped = defaultdict(list)
    for outcome in outcomes:
        prediction = outcome.prediction
        payload = prediction.payload or {}
        model_id, model_version = payload.get("model_id"), payload.get("model_version")
        if model_id is None or not model_version:
            continue
        probability = float(prediction.probability or 0.0)
        if not math.isfinite(probability) or not 0.0 <= probability <= 1.0:
            continue
        actual_direction = str(outcome.actual_direction or "").upper()
        if actual_direction not in {"UP", "BUY", "LONG", "DOWN", "SELL", "SHORT"}:
            continue
        actual_up = actual_direction in {"UP", "BUY", "LONG"}
        # Prediction.probability is the ensemble's probability for class 1 (UP),
        # not confidence in whichever direction happened to be selected.
        grouped[(str(model_id), str(model_version))].append({
            "correct": bool(outcome.correct),
            "brier": (probability - float(actual_up)) ** 2,
        })

    measured, degraded = [], []
    for (model_id, model_version), rows in grouped.items():
        if len(rows) < max(1, int(minimum_samples)):
            continue
        try:
            model = AIModel.objects.get(pk=int(model_id), version=model_version)
        except (AIModel.DoesNotExist, TypeError, ValueError):
            continue
        accuracy = sum(row["correct"] for row in rows) / len(rows)
        brier = sum(row["brier"] for row in rows) / len(rows)
        metadata = dict(model.metadata or {})
        baseline = dict(metadata.get("validation") or {})
        try:
            baseline_brier, baseline_accuracy = float(baseline["brier_score"]), float(baseline["accuracy"])
            baseline_available = math.isfinite(baseline_brier) and math.isfinite(baseline_accuracy)
        except (KeyError, TypeError, ValueError, OverflowError):
            baseline_brier = baseline_accuracy = None
            baseline_available = False
        if baseline_available:
            brier_delta, accuracy_delta = brier - baseline_brier, accuracy - baseline_accuracy
            drift_status = "degraded" if brier_delta >= 0.05 or accuracy_delta <= -0.10 else "stable"
        else:
            brier_delta = accuracy_delta = None
            drift_status = "not_measured"
        drift = {
            "status": drift_status, "sample_size": len(rows),
            "measured_accuracy": round(accuracy, 6), "measured_brier_score": round(brier, 6),
            "baseline_accuracy": baseline_accuracy, "baseline_brier_score": baseline_brier,
            "accuracy_delta": round(accuracy_delta, 6) if accuracy_delta is not None else None,
            "brier_delta": round(brier_delta, 6) if brier_delta is not None else None,
            "checked_at": timezone.now().isoformat(),
            "source": "resolved_broker_market_prediction_outcomes",
        }
        feature_status = str(metadata.get("feature_drift_status") or "not_measured")
        overall_status = _combined_drift_status(drift_status, feature_status)
        metadata["drift_status"], metadata["drift_measurement"] = overall_status, drift
        with transaction.atomic():
            AIModel.objects.filter(pk=model.pk, version=model_version).update(metadata=metadata)
        measured.append({"model_id": model.pk, "model_version": model.version, **drift})
        if drift_status == "degraded":
            degraded.append(measured[-1])
            logger.warning("ai.model_calibration_drift_detected", extra=measured[-1])
    return {
        "status": "checked", "models_measured": len(measured),
        "models_with_degradation": len(degraded), "measurements": measured,
        "degraded": degraded, "automatic_retraining": False, "automatic_promotion": False,
    }


@job_task
def check_feature_drift(minimum_samples=30, batch_size=500):
    """Compare recent point-in-time feature populations with each champion's training distribution."""
    import logging
    import math
    import numpy as np
    from .models import AIModel, Prediction
    from .training_dataset import _timeframe_storage_aliases

    logger = logging.getLogger(__name__)
    measurements = []
    models = AIModel.objects.filter(status__in=("champion", "active")).order_by("-created_at")
    for model in models.iterator():
        parts = str(model.name or "").rsplit("-", 2)
        if len(parts) != 3:
            continue
        symbol, timeframe, _algorithm = parts
        metadata = dict(model.metadata or {})
        baseline = metadata.get("feature_drift_baseline") or {}
        distributions = baseline.get("distributions") or {}
        if not distributions:
            continue
        recent = list(
            Prediction.objects.filter(
                symbol=symbol, timeframe__in=_timeframe_storage_aliases(timeframe)
            ).order_by("-created_at").values_list("payload", flat=True)[:max(1, min(int(batch_size), 2000))]
        )
        if len(recent) < max(1, int(minimum_samples)):
            continue
        scores = {}
        for feature_name, reference in distributions.items():
            try:
                edges = np.asarray(reference["edges"], dtype=np.float64)
                expected = np.asarray(reference["proportions"], dtype=np.float64)
                values = np.asarray([
                    float((payload.get("feature_values") or {})[feature_name])
                    for payload in recent
                    if feature_name in (payload.get("feature_values") or {})
                    and math.isfinite(float((payload.get("feature_values") or {})[feature_name]))
                ], dtype=np.float64)
                if len(values) < max(1, int(minimum_samples)) or len(edges) != len(expected) + 1:
                    continue
                counts, _ = np.histogram(values, bins=edges)
                actual = counts.astype(np.float64) / max(int(counts.sum()), 1)
                epsilon = 1e-6
                psi = float(np.sum((actual - expected) * np.log((actual + epsilon) / (expected + epsilon))))
                if math.isfinite(psi):
                    scores[feature_name] = psi
            except (KeyError, TypeError, ValueError, OverflowError, FloatingPointError):
                continue
        if not scores:
            continue
        max_psi = max(scores.values())
        mean_psi = sum(scores.values()) / len(scores)
        feature_status = "degraded" if max_psi >= 0.25 else "warning" if max_psi >= 0.10 else "stable"
        measurement = {
            "status": feature_status,
            "sample_size": len(recent),
            "features_measured": len(scores),
            "max_psi": round(max_psi, 6),
            "mean_psi": round(mean_psi, 6),
            "thresholds": {"warning": 0.10, "degraded": 0.25},
            "checked_at": timezone.now().isoformat(),
            "source": "persisted_point_in_time_prediction_features",
        }
        metadata["feature_drift_status"] = feature_status
        metadata["feature_drift_measurement"] = measurement
        outcome_status = str(metadata.get("drift_measurement", {}).get("status") or "not_measured")
        metadata["drift_status"] = _combined_drift_status(feature_status, outcome_status)
        AIModel.objects.filter(pk=model.pk, version=model.version).update(metadata=metadata)
        measurements.append({"model_id": model.pk, "model_version": model.version, **measurement})
        if feature_status == "degraded":
            logger.warning("ai.feature_population_drift_detected", extra=measurements[-1])
    return {
        "status": "checked", "models_measured": len(measurements),
        "degraded": [item for item in measurements if item["status"] == "degraded"],
        "measurements": measurements,
    }


@job_task(bind=True, name="apps.ai_engine.tasks.run_manual_training")
def run_manual_training(self, job_id, user_id, symbol=None, timeframe="M1", min_accuracy=0.52, round_trip_cost_bps=0.0):
    """Run an administrator-requested training batch and persist real progress.

    This task is never scheduled. It is enqueued only by the admin training
    page after an explicit POST, and it uses canonical active/tradable symbols.
    """
    import logging
    from django.db import close_old_connections
    from django.utils import timezone
    from .models import TrainingJob
    from .training import MarketModelTrainer, normalize_timeframe
    from apps.market_data.services import MarketDataService

    logger = logging.getLogger(__name__)
    close_old_connections()
    job = TrainingJob.objects.get(pk=job_id, user_id=user_id)
    started = timezone.now()
    canonical_timeframe = normalize_timeframe(timeframe)
    if symbol:
        symbols = [symbol]
    else:
        symbols = list(MarketDataService.symbols.catalogue(active=True, tradable=True).order_by("symbol").values_list("symbol", flat=True))
    results = {}
    trained = skipped = 0
    job.status = "running"
    job.started_at = started
    job.metrics = {**(job.metrics or {}), "symbols_total": len(symbols), "completed_symbols": 0, "progress_percent": 0, "current_symbol": symbols[0] if symbols else None}
    job.save(update_fields=["status", "started_at", "metrics"])
    try:
        for index, market_symbol in enumerate(symbols, start=1):
            try:
                result = MarketModelTrainer().train_symbol(market_symbol, canonical_timeframe, min_accuracy, round_trip_cost_bps)
                results[market_symbol] = {"status": "trained", **result}
                trained += 1
            except Exception as exc:
                logger.warning("Manual AI model training skipped for instrument", extra={"symbol": market_symbol, "timeframe": canonical_timeframe, "job_id": job.pk, "error": str(exc)})
                results[market_symbol] = {"status": "skipped", "error": str(exc)}
                skipped += 1
            job.metrics = {
                **(job.metrics or {}), "results": results, "trained": trained, "skipped": skipped,
                "completed_symbols": index, "symbols_total": len(symbols),
                "progress_percent": round(index * 100 / len(symbols)) if symbols else 100,
                "current_symbol": symbols[index] if index < len(symbols) else None,
            }
            job.save(update_fields=["metrics"])
        job.status = "completed" if trained else "failed"
        job.completed_at = timezone.now()
        job.duration = max(0.0, (job.completed_at - started).total_seconds())
        job.metrics = {**(job.metrics or {}), "status": job.status, "message": "Training batch completed." if trained else "No instrument passed the available-data and validation gates."}
        job.save(update_fields=["status", "completed_at", "duration", "metrics"])
        return {"job_id": job.pk, "status": job.status, "trained": trained, "skipped": skipped, "symbols_total": len(symbols)}
    except Exception as exc:
        job.status = "failed"
        job.completed_at = timezone.now()
        job.duration = max(0.0, (job.completed_at - started).total_seconds())
        job.metrics = {**(job.metrics or {}), "error": str(exc), "progress_percent": int((job.metrics or {}).get("progress_percent", 0))}
        job.save(update_fields=["status", "completed_at", "duration", "metrics"])
        logger.exception("Manual AI model training batch failed", extra={"job_id": job.pk, "user_id": user_id})
        raise
    finally:
        close_old_connections()


@job_task(name="apps.ai_engine.tasks.migrate_legacy_r2_model_artifacts")
def migrate_legacy_r2_model_artifacts():
    """Move any remaining verified legacy R2 artifacts into the existing database."""
    if os.environ.get("CLOUDFLARE_R2_MIGRATION_COMPLETE", "").strip().lower() == "true":
        return {"status": "complete", "migrated": 0}
    from django.core.management import call_command
    from apps.ai_engine.models import AIModel, AIModelArtifact

    has_legacy_models = any(
        str((metadata or {}).get("artifact") or "").startswith("r2://")
        for metadata in AIModel.objects.values_list("metadata", flat=True).iterator()
    )
    has_pending_cleanup = AIModelArtifact.objects.exclude(legacy_source_uri="").exists()
    has_legacy_credentials = all(
        os.environ.get(name, "").strip()
        for name in (
            "CLOUDFLARE_R2_ACCOUNT_ID",
            "CLOUDFLARE_R2_ACCESS_KEY_ID",
            "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
            "CLOUDFLARE_R2_BUCKET",
        )
    )
    if not has_legacy_models and not has_pending_cleanup and not has_legacy_credentials:
        return {"status": "complete", "migrated": 0}
    call_command("migrate_r2_model_artifacts", "--delete-source", "--delete-bucket")
    return {"status": "complete", "migrated": True}
