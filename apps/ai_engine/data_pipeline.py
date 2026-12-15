"""Broker-agnostic AI training data pipeline.

All research data comes from the persisted canonical market_data.Candle store.
Broker APIs are ingestion sources, never a training/research data source.
"""
from __future__ import annotations

from datetime import timedelta
import logging
import math
from typing import Any

from django.utils import timezone

from apps.market_data.models import Tick
from apps.market_data.services import MarketDataService
from apps.market_data.historical import normalize_timeframe
from apps.market_data.research_data import ResearchDataService


logger = logging.getLogger(__name__)


def clean_candle_rows(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Validate broker OHLCV structure and unique chronological timestamps.

    This deliberately does not interpolate gaps or discard structurally valid
    extreme moves: synthetic-market spikes can be genuine broker observations.
    """
    cleaned: list[dict[str, Any]] = []
    invalid = 0
    duplicates = 0
    previous_epoch = None
    for row in rows:
        try:
            values = {name: float(row[name]) for name in ("open", "high", "low", "close")}
            epoch = int(row["epoch"])
            volume_raw = row.get("volume")
            volume = None if volume_raw is None else float(volume_raw)
            if not all(math.isfinite(value) for value in values.values()):
                raise ValueError("non_finite_ohlc")
            if any(value <= 0 for value in values.values()):
                raise ValueError("non_positive_ohlc")
            if values["high"] < max(values["open"], values["close"], values["low"]):
                raise ValueError("invalid_high")
            if values["low"] > min(values["open"], values["close"], values["high"]):
                raise ValueError("invalid_low")
            if volume is not None and (not math.isfinite(volume) or volume < 0):
                raise ValueError("invalid_volume")
            if epoch < 0:
                raise ValueError("invalid_epoch")
        except (KeyError, TypeError, ValueError, OverflowError):
            invalid += 1
            continue
        if previous_epoch is not None and epoch <= previous_epoch:
            if epoch == previous_epoch:
                duplicates += 1
            else:
                invalid += 1
            continue
        cleaned.append({**row, **values, "volume": volume, "epoch": epoch})
        previous_epoch = epoch
    return cleaned, {"invalid_rows_discarded": invalid, "duplicate_timestamps_discarded": duplicates}




class AIDataPipeline:
    """Read canonical persisted broker data and prepare deterministic datasets."""

    MIN_CANDLES = 250

    def __init__(self):
        self.research_data = ResearchDataService()

    def snapshot(self, timeframe="M1", lookback_hours=168, symbol=None):
        timeframe = normalize_timeframe(timeframe)
        cutoff_epoch = int((timezone.now() - timedelta(hours=lookback_hours)).timestamp())
        if symbol:
            market = self.research_data.market(symbol)
            rows = self.research_data.candles(
                market.symbol, timeframe, limit=10000, start_epoch=cutoff_epoch
            )
            return [
                {"broker": market.broker, "symbol": market.symbol, "timeframe": timeframe, **row}
                for row in rows
            ]

        rows = []
        for market in MarketDataService.symbols.catalogue(
            active=True, tradable=True
        ).iterator():
            try:
                candles = self.research_data.candles(
                    market.symbol, timeframe, limit=10000, start_epoch=cutoff_epoch
                )
            except ValueError as exc:
                # Eligibility can change during a long scan; skip only this symbol.
                logger.warning("ai_data_pipeline.symbol_skipped symbol=%s reason=%s", market.symbol, str(exc)[:200])
                continue
            rows.extend(
                {"broker": market.broker, "symbol": market.symbol, "timeframe": timeframe, **row}
                for row in candles
            )
        return rows

    def health(self, timeframe="M1"):
        timeframe = normalize_timeframe(timeframe)
        cutoff_epoch = int((timezone.now() - timedelta(hours=1)).timestamp())
        result = []
        for item in MarketDataService.symbols.catalogue(
            active=True, tradable=True
        ).iterator():
            try:
                candles = self.research_data.candles(
                    item.symbol, timeframe, limit=10000, start_epoch=cutoff_epoch
                )
                latest = self.research_data.latest(item.symbol, timeframe)
            except ValueError as exc:
                logger.warning("ai_data_health.symbol_skipped symbol=%s reason=%s", item.symbol, str(exc)[:200])
                continue
            ticks = Tick.objects.filter(symbol=item, epoch__gte=cutoff_epoch).count()
            result.append({
                "broker": item.broker,
                "symbol": item.symbol,
                "candles_last_hour": len(candles),
                "ticks_last_hour": ticks,
                "latest_candle_epoch": latest["epoch"] if latest else None,
                "ready": bool(candles),
            })
        return result

    def training_summary(self, timeframe="M1", lookback_hours=168):
        timeframe = normalize_timeframe(timeframe)
        rows = self.snapshot(timeframe=timeframe, lookback_hours=lookback_hours)
        return {
            "timeframe": timeframe,
            "lookback_hours": lookback_hours,
            "rows": len(rows),
            "brokers": sorted({row["broker"] for row in rows}),
            "symbols": sorted({row["symbol"] for row in rows}),
            "ready": len(rows) >= self.MIN_CANDLES,
        }

    def dataset(self, symbol, timeframe="M1", limit=5000):
        """Return chronologically ordered persisted OHLCV rows for model construction."""
        canonical = normalize_timeframe(timeframe)
        raw = self.research_data.candles(symbol, canonical, limit=limit)
        cleaned, quality = clean_candle_rows(raw)
        self.last_dataset_quality = quality
        if quality["invalid_rows_discarded"] or quality["duplicate_timestamps_discarded"]:
            logger.warning(
                "ai_training_candle_quality_filter",
                extra={"symbol": symbol, "timeframe": canonical, **quality},
            )
        return cleaned

    def dataset_metadata(self, symbol, timeframe="M1") -> dict[str, Any]:
        """Return provenance identifying the canonical persisted research source."""
        timeframe = normalize_timeframe(timeframe)
        market_symbol = self.research_data.market(symbol)
        latest = self.research_data.latest(symbol, timeframe)
        return {
            "broker": market_symbol.broker,
            "symbol": market_symbol.symbol,
            "timeframe": timeframe,
            "source": "market_data.Candle",
            "storage": "database",
            "latest_epoch": latest["epoch"] if latest else None,
            "generated_at": timezone.now().isoformat(),
        }
