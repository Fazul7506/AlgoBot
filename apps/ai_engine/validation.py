from __future__ import annotations

from typing import Any
import numpy as np
from sklearn.metrics import accuracy_score, precision_score, recall_score, f1_score, roc_auc_score, brier_score_loss, log_loss


def _trading_metrics(y_true: np.ndarray, y_pred: np.ndarray, returns: np.ndarray, cost_bps: float = 0.0) -> dict[str, float]:
    """Event-level directional returns net of the explicitly supplied round-trip cost."""
    friction = max(0.0, float(cost_bps)) / 10000.0
    gross = np.where(y_pred.astype(int) == 1, returns, -returns)
    signed = gross - friction
    wins, losses = signed[signed > 0], signed[signed < 0]
    equity = np.cumprod(1.0 + signed) - 1.0
    peak = np.maximum.accumulate(np.concatenate(([0.0], equity)))
    drawdown = (np.concatenate(([0.0], equity)) - peak)
    max_drawdown = float(abs(drawdown.min())) if len(drawdown) else 0.0
    gross_profit = float(wins.sum()) if len(wins) else 0.0
    gross_loss = float(abs(losses.sum())) if len(losses) else 0.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0 else (float("inf") if gross_profit > 0 else 0.0)
    mean = float(signed.mean()) if len(signed) else 0.0
    std = float(signed.std(ddof=1)) if len(signed) > 1 else 0.0
    sharpe = mean / std * np.sqrt(len(signed)) if std > 0 else 0.0
    downside = signed[signed < 0]
    downside_std = float(downside.std(ddof=1)) if len(downside) > 1 else 0.0
    sortino = mean / downside_std * np.sqrt(len(signed)) if downside_std > 0 else 0.0
    return {
        "gross_expectancy": float(gross.mean()) if len(gross) else 0.0,
        "expectancy": mean, "win_rate": float((signed > 0).mean()) if len(signed) else 0.0,
        "profit_factor": profit_factor, "max_drawdown": max_drawdown,
        "sharpe": float(sharpe), "sortino": float(sortino),
        "total_return": float(np.prod(1.0 + signed) - 1.0) if len(signed) else 0.0,
        "trades": float(len(signed)), "round_trip_cost_bps": float(cost_bps),
    }


def classification_metrics(y_true: np.ndarray, y_pred: np.ndarray, probability: np.ndarray | None = None) -> dict[str, float]:
    result = {
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "precision": float(precision_score(y_true, y_pred, zero_division=0)),
        "recall": float(recall_score(y_true, y_pred, zero_division=0)),
        "f1": float(f1_score(y_true, y_pred, zero_division=0)),
        "auc": float(roc_auc_score(y_true, probability)) if probability is not None and len(np.unique(y_true)) > 1 else 0.5,
    }
    if probability is not None:
        clipped = np.clip(probability, 1e-7, 1 - 1e-7)
        result["brier_score"] = float(brier_score_loss(y_true, clipped))
        result["log_loss"] = float(log_loss(y_true, clipped, labels=[0, 1]))
        bins = np.linspace(0.0, 1.0, 11)
        ece = 0.0
        for left, right in zip(bins[:-1], bins[1:]):
            mask = (clipped >= left) & (clipped < right if right < 1 else clipped <= right)
            if np.any(mask):
                ece += float(mask.mean()) * abs(float(y_true[mask].mean()) - float(clipped[mask].mean()))
        result["expected_calibration_error"] = float(ece)
    return result



def purged_calibration_split(indices: np.ndarray, starts: np.ndarray, ends: np.ndarray, *, fraction: float = 0.20, min_calibration: int = 25, min_training: int = 75) -> tuple[np.ndarray, np.ndarray]:
    """Split chronological event indices while purging labels crossing calibration start.

    Calibration events are also made non-overlapping so their observations are
    not treated as independent outcomes when fitting the probability calibrator.
    """
    indices = np.asarray(indices, dtype=np.int64)
    if len(indices) < min_training + min_calibration:
        raise ValueError("Insufficient observations for a purged calibration split")
    calibration_count = max(min_calibration, int(len(indices) * fraction))
    candidates = indices[-calibration_count:]
    selected = []
    last_exit = -1
    for candidate in candidates:
        if starts[candidate] >= last_exit:
            selected.append(int(candidate))
            last_exit = int(ends[candidate])
    if len(selected) < min_calibration:
        raise ValueError("Insufficient non-overlapping calibration events")
    calibration = np.asarray(selected, dtype=np.int64)
    calibration_start = starts[calibration[0]]
    training = indices[ends[indices] < calibration_start]
    if len(training) < min_training:
        raise ValueError("Insufficient training observations after calibration-boundary purging")
    return training, calibration


def walk_forward_validate(model_factory, X: np.ndarray, y: np.ndarray, returns: np.ndarray, folds: int = 5, *, label_end_indices: np.ndarray | None = None, sample_start_indices: np.ndarray | None = None, cost_bps: float = 0.0, min_probability: float = 0.55) -> dict[str, Any]:
    """Expanding walk-forward validation with label-horizon purging and abstention."""
    n = len(X)
    if len(y) != n or len(returns) != n:
        raise ValueError("Feature, label and return arrays must have equal lengths")
    ends = np.asarray(label_end_indices if label_end_indices is not None else np.arange(n), dtype=np.int64)
    starts = np.asarray(sample_start_indices if sample_start_indices is not None else np.arange(n), dtype=np.int64)
    if len(ends) != n or len(starts) != n:
        raise ValueError("Label start/end indices must align with the feature rows")
    min_train = max(100, n // (folds + 1))
    step = max(1, (n - min_train) // folds)
    fold_metrics: list[dict[str, Any]] = []
    for fold in range(folds):
        test_start = min_train + fold * step
        test_end = min(n, test_start + step)
        if test_end <= test_start or test_start >= n:
            continue
        test_start_observation = starts[test_start]
        train_indices = np.flatnonzero(ends < test_start_observation)
        if len(train_indices) < 100 or len(np.unique(y[train_indices])) < 2:
            continue
        # Evaluate non-overlapping event trades so simultaneous barrier labels
        # are not counted as independent capital deployments.
        candidate_indices = np.arange(test_start, test_end)
        selected_indices = []
        last_exit = -1
        for candidate in candidate_indices:
            if starts[candidate] >= last_exit:
                selected_indices.append(int(candidate))
                last_exit = int(ends[candidate])
        test_indices = np.asarray(selected_indices, dtype=np.int64)
        if len(test_indices) < 2 or len(np.unique(y[test_indices])) < 2:
            continue
        # Reserve the latest slice of each training window for probability
        # calibration. The base estimator never sees those calibration labels.
        try:
            base_indices, calibration_indices = purged_calibration_split(
                train_indices, starts, ends, fraction=0.20, min_calibration=25, min_training=75,
            )
        except ValueError:
            continue
        if len(np.unique(y[base_indices])) < 2 or len(np.unique(y[calibration_indices])) < 2:
            continue
        model = model_factory()
        model.fit(X[base_indices], y[base_indices])
        calibrator = None
        if hasattr(model, "predict_proba"):
            from sklearn.linear_model import LogisticRegression
            calibration_raw = model.predict_proba(X[calibration_indices])[:, 1]
            calibrator = LogisticRegression(solver="lbfgs", random_state=42)
            calibrator.fit(calibration_raw.reshape(-1, 1), y[calibration_indices])
            raw_probability = model.predict_proba(X[test_indices])[:, 1]
            probability = calibrator.predict_proba(raw_probability.reshape(-1, 1))[:, 1]
        else:
            probability = None
        prediction = (probability >= min_probability).astype(int) if probability is not None else model.predict(X[test_indices])
        active = np.ones(len(test_indices), dtype=bool) if probability is None else np.maximum(probability, 1.0 - probability) >= min_probability
        if not np.any(active):
            continue
        selected_y, selected_pred = y[test_indices][active], prediction[active]
        selected_returns = returns[test_indices][active]
        selected_probability = probability[active] if probability is not None else None
        fold_metrics.append({
            "fold": fold + 1, "train_samples": int(len(base_indices)),
            "calibration_samples": int(len(calibration_indices)),
            "purged_samples": int(test_start - len(train_indices)),
            "test_samples": int(len(candidate_indices)), "non_overlapping_events": int(len(test_indices)), "trades": int(active.sum()),
            "coverage": float(active.mean()),
            **classification_metrics(selected_y, selected_pred, selected_probability),
            **_trading_metrics(selected_y, selected_pred, selected_returns, cost_bps),
        })
    if not fold_metrics:
        raise ValueError("Unable to construct purged walk-forward validation folds with sufficient class diversity")
    keys = ["accuracy", "precision", "recall", "f1", "auc", "expectancy", "gross_expectancy", "win_rate", "profit_factor", "max_drawdown", "sharpe", "sortino", "total_return", "coverage"]
    aggregate = {key: float(np.mean([m[key] for m in fold_metrics])) for key in keys}
    aggregate["profit_factor"] = float(np.mean([min(m["profit_factor"], 10.0) for m in fold_metrics]))
    for key in ("brier_score", "log_loss", "expected_calibration_error"):
        values = [m[key] for m in fold_metrics if key in m]
        if values:
            aggregate[key] = float(np.mean(values))
    aggregate["round_trip_cost_bps"] = float(cost_bps)
    aggregate["fold_count"] = len(fold_metrics)
    return {"folds": fold_metrics, "aggregate": aggregate}
