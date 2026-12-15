from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone as dt_timezone
from typing import Any

import numpy as np
from django.db.models import Q

from .data_pipeline import AIDataPipeline
from .models import PredictionOutcome
from .candlestick_features import FEATURE_NAMES, feature_vector

AI_FEEDBACK_FEATURE_NAMES = ("ai_feedback_accuracy", "ai_feedback_mean_return", "ai_feedback_sample_count")
STRATEGY_FEATURE_NAMES = ("strategy_signal_bias", "strategy_signal_confidence", "strategy_signal_count")
EXTERNAL_SIGNAL_FEATURE_NAMES = (
    "sentiment_compound", "sentiment_positive", "sentiment_negative",
    "sentiment_age_minutes", "sentiment_available", "orderbook_imbalance",
    "orderbook_total_depth", "orderbook_spread_bps", "orderbook_available",
)
MODEL_FEATURE_NAMES = tuple(FEATURE_NAMES) + AI_FEEDBACK_FEATURE_NAMES + STRATEGY_FEATURE_NAMES + EXTERNAL_SIGNAL_FEATURE_NAMES


@dataclass(frozen=True)
class FeatureDataset:
    X: np.ndarray
    y: np.ndarray
    next_returns: np.ndarray
    label_end_indices: np.ndarray
    sample_start_indices: np.ndarray
    metadata: dict[str, Any]
    next_tick_y: np.ndarray | None = None
    next_candle_y: np.ndarray | None = None
    reversal_y: np.ndarray | None = None
    head_X: np.ndarray | None = None


def _timeframe_storage_aliases(timeframe: str) -> tuple[str, ...]:
    """Match canonical candle intervals and legacy AI/API interval labels."""
    value = str(timeframe or "M1").strip()
    aliases = {
        "1s": ("1s", "S1"), "5s": ("5s", "S5"), "15s": ("15s", "S15"),
        "30s": ("30s", "S30"), "1m": ("1m", "M1"), "2m": ("2m", "M2"),
        "5m": ("5m", "M5"), "10m": ("10m", "M10"), "15m": ("15m", "M15"),
        "30m": ("30m", "M30"), "1h": ("1h", "H1"), "4h": ("4h", "H4"),
        "1d": ("1d", "D1"),
    }
    canonical = value.lower()
    if canonical in aliases:
        return aliases[canonical]
    legacy = value.upper()
    reverse = {alias: values for values in aliases.values() for alias in values}
    return reverse.get(legacy, (value,))


def _historical_ai_feedback(symbol: str, timeframe: str, before_epoch: int) -> tuple[float, float, int]:
    before = datetime.fromtimestamp(int(before_epoch), tz=dt_timezone.utc)
    outcomes = PredictionOutcome.objects.filter(
        prediction__symbol=symbol,
        prediction__timeframe__in=_timeframe_storage_aliases(timeframe),
        resolved_at__isnull=False,
        resolved_at__lte=before,
    ).filter(Q(correct=True) | Q(correct=False)).order_by("-resolved_at")[:100]
    rows = list(outcomes.values_list("correct", "actual_return"))
    if not rows:
        return 0.0, 0.0, 0
    accuracy = sum(bool(correct) for correct, _ in rows) / len(rows)
    mean_return = sum(float(ret or 0.0) for _, ret in rows) / len(rows)
    return float(accuracy), float(mean_return), len(rows)


def current_ai_feedback(symbol: str, timeframe: str, before_epoch: int | None = None) -> tuple[float, float, int]:
    """Return only feedback that was resolved before the current market observation."""
    cutoff = datetime.now(tz=dt_timezone.utc) if before_epoch is None else datetime.fromtimestamp(int(before_epoch), tz=dt_timezone.utc)
    outcomes = PredictionOutcome.objects.filter(
        prediction__symbol=symbol,
        prediction__timeframe__in=_timeframe_storage_aliases(timeframe),
        resolved_at__isnull=False,
        resolved_at__lte=cutoff,
    ).filter(Q(correct=True) | Q(correct=False)).order_by("-resolved_at")[:100]
    rows = list(outcomes.values_list("correct", "actual_return"))
    if not rows:
        return 0.0, 0.0, 0
    accuracy = sum(bool(correct) for correct, _ in rows) / len(rows)
    mean_return = sum(float(ret or 0.0) for _, ret in rows) / len(rows)
    return float(accuracy), float(mean_return), len(rows)


def current_strategy_signal_features(symbol: str, timeframe: str, before_epoch: int | None = None) -> tuple[float, float, int]:
    """Aggregate recent persisted strategy signals without leaking future timestamps."""
    from apps.strategies.models import StrategySignal

    cutoff = datetime.now(tz=dt_timezone.utc) if before_epoch is None else datetime.fromtimestamp(int(before_epoch), tz=dt_timezone.utc)
    signals = StrategySignal.objects.filter(
        symbol=symbol,
        timestamp__lte=cutoff,
        configuration__timeframe__in=_timeframe_storage_aliases(timeframe),
    ).order_by("-timestamp")[:100]
    rows = list(signals.values_list("signal", "confidence"))
    if not rows:
        return 0.0, 0.0, 0
    def bias(signal):
        value = str(signal or "").upper()
        return 1.0 if value in {"BUY", "LONG", "UP", "CALL"} else -1.0 if value in {"SELL", "SHORT", "DOWN", "PUT"} else 0.0
    return (
        float(sum(bias(signal) for signal, _ in rows) / len(rows)),
        float(sum(float(confidence or 0.0) for _, confidence in rows) / len(rows) / 100.0),
        len(rows),
    )


def build_direction_dataset(
    symbol: str, timeframe: str = "M1", limit: int = 5000,
    *, vertical_horizon: int = 5, barrier_volatility_multiple: float = 1.5,
) -> FeatureDataset:
    """Build an as-of feature set with volatility-scaled triple-barrier labels.

    Upper/lower barriers are based only on volatility observable at the event
    start. If both barriers are touched inside the same candle the event is
    discarded because OHLC data cannot establish which barrier was first.
    Vertical-barrier events are labelled by their signed terminal return.
    """
    pipeline = AIDataPipeline()
    candles = pipeline.dataset(symbol, timeframe=timeframe, limit=limit)
    if len(candles) < max(251, vertical_horizon + 80):
        raise ValueError(f"Insufficient candles for {symbol}/{timeframe}: {len(candles)}")
    if vertical_horizon < 1 or barrier_volatility_multiple <= 0:
        raise ValueError("Triple-barrier horizon and volatility multiple must be positive")

    from apps.market_data.constants import TIMEFRAMES
    canonical_timeframe = pipeline.research_data.timeframe(timeframe)
    expected_interval = int(TIMEFRAMES.get(canonical_timeframe, 0))
    epochs = np.asarray([int(row["epoch"]) for row in candles], dtype=np.int64)
    intervals = np.diff(epochs)
    closes = np.asarray([float(row["close"]) for row in candles], dtype=np.float64)
    highs = np.asarray([float(row["high"]) for row in candles], dtype=np.float64)
    lows = np.asarray([float(row["low"]) for row in candles], dtype=np.float64)
    log_returns = np.diff(np.log(np.maximum(closes, 1e-12)))
    rows: list[list[float]] = []
    labels: list[int] = []
    event_returns: list[float] = []
    label_end_indices: list[int] = []
    sample_start_indices: list[int] = []
    feedback_rows = 0
    next_tick_labels: list[float] = []
    next_candle_labels: list[int] = []
    reversal_labels: list[int] = []
    head_rows: list[list[float]] = []
    # Tick-head labels are built only from persisted broker-ingested ticks.
    # The first two ticks must occur after the completed feature candle; no
    # candle close is allowed to peek into ticks that happened inside it.
    from apps.market_data.models import Tick, MarketSymbol
    market_symbol = MarketSymbol.objects.filter(symbol=symbol, is_active=True, is_tradable=True).first()
    tick_epochs: list[int] = []
    tick_quotes: list[float] = []
    if market_symbol is not None:
        tick_rows = Tick.objects.filter(
            symbol=market_symbol,
            epoch__gt=int(candles[60]["epoch"]),
        ).order_by("epoch", "id").values_list("epoch", "quote")
        for tick_epoch, tick_quote in tick_rows.iterator(chunk_size=5000):
            try:
                quote = float(tick_quote)
                if np.isfinite(quote) and quote > 0:
                    tick_epochs.append(int(tick_epoch))
                    tick_quotes.append(quote)
            except (TypeError, ValueError, OverflowError):
                continue
    tick_epochs_array = np.asarray(tick_epochs, dtype=np.int64)
    tick_quotes_array = np.asarray(tick_quotes, dtype=np.float64)
    from bisect import bisect_right
    last_tick_pair_end = -1
    ambiguous_events = 0
    gap_events_discarded = 0
    from .external_signals import ExternalSignalTimeline
    signal_timeline = ExternalSignalTimeline(symbol, int(candles[60]["epoch"]), int(candles[-1]["epoch"]))

    for i in range(60, len(candles) - vertical_horizon):
        try:
            # Do not train across missing candle intervals. Never fill or
            # synthesize absent bars; discard only the affected event window.
            if expected_interval and np.any(intervals[i - 59 : i + vertical_horizon] > expected_interval * 1.5):
                gap_events_discarded += 1
                continue
            window = candles[i - 59 : i + 1]
            features = list(feature_vector(window))
            accuracy, mean_return, count = _historical_ai_feedback(symbol, timeframe, int(candles[i]["epoch"]))
            signal_bias, signal_confidence, signal_count = current_strategy_signal_features(symbol, timeframe, int(candles[i]["epoch"]))
            features.extend([accuracy, mean_return, float(count), signal_bias, signal_confidence, float(signal_count)])
            features.extend(signal_timeline.features(int(candles[i]["epoch"])).values())
            entry = closes[i]
            if not np.isfinite(entry) or entry <= 0:
                continue
            # Store the auxiliary-head feature row independently of the
            # triple-barrier label. Ambiguous barrier events must not bias the
            # next-tick, next-candle or reversal training populations.
            head_rows.append(features)
            next_return = (closes[i + 1] - closes[i]) / closes[i]
            if not np.isfinite(next_return) or next_return == 0:
                next_candle_labels.append(-1)
                reversal_labels.append(-1)
            else:
                next_direction = int(next_return > 0)
                prior_return = (closes[i] - closes[max(0, i - 3)]) / closes[max(0, i - 3)]
                prior_direction = int(prior_return > 0)
                next_candle_labels.append(next_direction)
                reversal_labels.append(int(next_direction != prior_direction) if prior_return != 0 else -1)
            if len(tick_epochs_array):
                completed_candle_epoch = int(candles[i]["epoch"]) + expected_interval
                tick_index = bisect_right(tick_epochs, completed_candle_epoch)
                if tick_index + 1 < len(tick_quotes_array) and tick_index > last_tick_pair_end:
                    tick_delta = tick_quotes_array[tick_index + 1] - tick_quotes_array[tick_index]
                    next_tick_labels.append(1.0 if tick_delta > 0 else 0.0 if tick_delta < 0 else float("nan"))
                    last_tick_pair_end = tick_index + 1
                else:
                    next_tick_labels.append(float("nan"))
            else:
                next_tick_labels.append(float("nan"))

            # The 20 returns end at the event start; no future observations enter volatility.
            observed_volatility = float(np.std(log_returns[max(0, i - 20):i], ddof=1))
            if not np.isfinite(observed_volatility) or observed_volatility <= 0:
                continue
            barrier = entry * barrier_volatility_multiple * observed_volatility
            upper, lower = entry + barrier, entry - barrier
            label, realized, event_end = None, None, i + vertical_horizon
            for j in range(i + 1, i + vertical_horizon + 1):
                hit_upper = highs[j] >= upper
                hit_lower = lows[j] <= lower
                if hit_upper and hit_lower:
                    ambiguous_events += 1
                    label = None
                    break
                if hit_upper:
                    label, realized, event_end = 1, (upper - entry) / entry, j
                    break
                if hit_lower:
                    label, realized, event_end = 0, (lower - entry) / entry, j
                    break
            if label is None and realized is None and not (highs[i + 1:i + vertical_horizon + 1].max() >= upper and lows[i + 1:i + vertical_horizon + 1].min() <= lower):
                terminal_return = (closes[event_end] - entry) / entry
                if terminal_return == 0:
                    continue
                label = int(terminal_return > 0)
                realized = terminal_return
            if label is None or realized is None:
                continue
            rows.append(features)
            labels.append(int(label))
            event_returns.append(float(realized))
            label_end_indices.append(int(event_end))
            sample_start_indices.append(int(i))
            feedback_rows += int(count > 0)
        except (TypeError, ValueError, KeyError, FloatingPointError, OverflowError, IndexError):
            continue

    if len(head_rows) < 250:
        raise ValueError(f"Insufficient point-in-time feature rows for independent prediction heads: {len(head_rows)}")
    return FeatureDataset(
        X=np.asarray(rows, dtype=np.float64),
        y=np.asarray(labels, dtype=np.int8),
        next_returns=np.asarray(event_returns, dtype=np.float64),
        label_end_indices=np.asarray(label_end_indices, dtype=np.int64),
        sample_start_indices=np.asarray(sample_start_indices, dtype=np.int64),
        head_X=np.asarray(head_rows, dtype=np.float64),
        next_tick_y=np.asarray(next_tick_labels, dtype=np.float64),
        next_candle_y=np.asarray(next_candle_labels, dtype=np.int8),
        reversal_y=np.asarray(reversal_labels, dtype=np.int8),
        metadata={
            **pipeline.dataset_metadata(symbol, timeframe),
            **getattr(pipeline, "last_dataset_quality", {}),
            "gap_events_discarded": int(gap_events_discarded),
            "rows": len(rows), "head_rows": len(head_rows), "feature_count": len(MODEL_FEATURE_NAMES),
            "feature_set": list(MODEL_FEATURE_NAMES),
            "label": "triple_barrier_first_touch_direction",
            "prediction_heads": {
                "next_tick_direction": {"label_source": "two_consecutive_persisted_broker_ticks_after_completed_candle", "available_samples": int(np.isfinite(next_tick_labels).sum())},
                "next_candle_direction": {"label_source": "next_persisted_candle_close_vs_current_close", "available_samples": int(np.sum(np.asarray(next_candle_labels) >= 0))},
                "short_horizon_reversal_probability": {"label_source": "next_candle_direction_opposes_prior_three_candle_momentum", "available_samples": int(np.sum(np.asarray(reversal_labels) >= 0))},
            },
            "return_target": "realized_triple_barrier_event_return",
            "label_rule": "volatility_scaled_upper_lower_barriers_with_vertical_timeout",
            "vertical_horizon_candles": int(vertical_horizon),
            "barrier_volatility_multiple": float(barrier_volatility_multiple),
            "ambiguous_ohlc_events_discarded": int(ambiguous_events),
            "leakage_safe": True, "feedback_rows": feedback_rows,
            "feedback_source": "PredictionOutcome",
            "external_signal_sources": ["timestamped_RSS_VADER", "provider_supplied_Level2_orderbook"],
            "external_signals_are_asof_joined": True,
        },
    )
