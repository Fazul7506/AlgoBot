from __future__ import annotations

import asyncio
import json
import time
import logging

import websockets
from django.conf import settings
from django.core.management.base import BaseCommand
from asgiref.sync import sync_to_async
from channels.layers import get_channel_layer

from apps.market_data.deriv_sync import DERIV_PUBLIC_WS, sync_active_symbols
from apps.market_data.exceptions import ValidationError as MarketDataValidationError
from apps.market_data.services import MarketDataService
from apps.market_data.models import Candle
from apps.market_data.historical import persist_broker_chart_history

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Maintain the authoritative Deriv market catalogue and public tick stream."

    def handle(self, *args, **options):
        asyncio.run(self.run())

    async def desired_symbols(self):
        await sync_to_async(sync_active_symbols)()
        return set(await sync_to_async(list)(
            MarketDataService.symbols.catalogue(
                broker="deriv", active=True, tradable=True
            ).values_list("symbol", flat=True)
        ))

    async def reconcile_subscriptions(self, ws, desired, subscribed, subscription_ids, next_req_id):
        removed = subscribed - desired
        for symbol in sorted(removed):
            subscription_id = subscription_ids.pop(symbol, None)
            if subscription_id:
                await ws.send(json.dumps({"forget": subscription_id, "req_id": next_req_id}))
                next_req_id += 1
                subscribed.discard(symbol)
            else:
                # A subscription without a provider ID cannot be safely removed
                # individually. Rebuild the tick subscription set explicitly.
                await ws.send(json.dumps({"forget_all": "ticks", "req_id": next_req_id}))
                next_req_id += 1
                subscribed.clear()
                subscription_ids.clear()
                break
        if not subscribed and desired:
            additions = sorted(desired)
        else:
            additions = sorted(desired - subscribed)
        for symbol in additions:
            await ws.send(json.dumps({"ticks": symbol, "subscribe": 1, "req_id": next_req_id}))
            next_req_id += 1
            subscribed.add(symbol)
        return next_req_id

    async def replay_missing_candles(self, symbol, current_epoch, url):
        """Replay real Deriv 1-minute candles when persisted history has a gap."""
        semaphore = getattr(self, "_history_semaphore", None)
        if semaphore is None:
            semaphore = asyncio.Semaphore(3)
            self._history_semaphore = semaphore
        async with semaphore:
            try:
                latest = await sync_to_async(
                    lambda: Candle.objects.filter(
                        symbol__symbol=symbol, timeframe="1m"
                    ).order_by("-epoch").values_list("epoch", flat=True).first()
                )()
                if latest is not None and int(current_epoch) - int(latest) <= 120:
                    return {"status": "current", "symbol": symbol}
                async with websockets.connect(
                    url, open_timeout=10, close_timeout=5,
                    ping_interval=20, ping_timeout=30, max_size=2**20,
                ) as history_ws:
                    request_id = int(time.time() * 1000) % 2147483647
                    await history_ws.send(json.dumps({
                        "ticks_history": symbol, "end": "latest", "count": 500,
                        "style": "candles", "granularity": 60, "req_id": request_id,
                    }))
                    response = json.loads(await asyncio.wait_for(history_ws.recv(), timeout=20))
                if response.get("error"):
                    raise RuntimeError(str((response["error"] or {}).get("message") or "Deriv history request failed"))
                candles = response.get("candles")
                if not isinstance(candles, list):
                    raise RuntimeError("Deriv returned no candle history payload")
                result = await sync_to_async(persist_broker_chart_history)(symbol, "1m", candles)
                logger.info(
                    "deriv_candle_history_replayed",
                    extra={"symbol": symbol, "received": result.get("received"), "valid": result.get("valid"), "rejected": result.get("rejected")},
                )
                return result
            except Exception as exc:
                logger.warning(
                    "deriv_candle_history_replay_failed",
                    extra={"symbol": symbol, "error_type": type(exc).__name__},
                )
                return {"status": "unavailable", "symbol": symbol, "error_type": type(exc).__name__}

    async def run(self):
        url = getattr(settings, "DERIV_PUBLIC_WS_URL", DERIV_PUBLIC_WS)
        layer = get_channel_layer()
        reconnect_delay = 2
        stable_connection_seconds = 60.0
        while True:
            connected_at = None
            replay_tasks = {}
            try:
                desired = await self.desired_symbols()
                if not desired:
                    raise RuntimeError("No active tradable Deriv markets are available")
                async with websockets.connect(
                    url, open_timeout=10, close_timeout=5,
                    ping_interval=20, ping_timeout=30, max_size=2**20,
                ) as ws:
                    connected_at = time.monotonic()
                    subscribed = set()
                    subscription_ids = {}
                    req_id = 1
                    req_id = await self.reconcile_subscriptions(
                        ws, desired, subscribed, subscription_ids, req_id
                    )
                    next_catalogue_refresh = time.monotonic() + 30
                    next_catalogue_sync = time.monotonic() + 60
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=30)
                        except asyncio.TimeoutError:
                            raw = None
                        if time.monotonic() >= next_catalogue_sync:
                            await sync_to_async(sync_active_symbols)()
                            next_catalogue_sync = time.monotonic() + 60
                        if time.monotonic() >= next_catalogue_refresh:
                            desired = set(await sync_to_async(list)(
                                MarketDataService.symbols.catalogue(
                                    broker="deriv", active=True, tradable=True
                                ).values_list("symbol", flat=True)
                            ))
                            req_id = await self.reconcile_subscriptions(
                                ws, desired, subscribed, subscription_ids, req_id
                            )
                            next_catalogue_refresh = time.monotonic() + 30
                        if raw is None:
                            continue
                        message = json.loads(raw)
                        if message.get("error"):
                            logger.warning(
                                "deriv_market_stream_message_rejected",
                                extra={"error_code": (message["error"] or {}).get("code")},
                            )
                            continue
                        tick = message.get("tick") or {}
                        if message.get("msg_type") != "tick":
                            continue
                        symbol = str(tick.get("symbol") or "")
                        quote, epoch = tick.get("quote"), tick.get("epoch")
                        if not symbol or quote is None or epoch is None:
                            continue
                        subscription = message.get("subscription") or {}
                        if subscription.get("id"):
                            subscription_ids[symbol] = str(subscription["id"])
                        try:
                            payload = await sync_to_async(self.ingest)(tick)
                        except MarketDataValidationError as exc:
                            logger.warning(
                                "deriv_market_tick_rejected",
                                extra={"symbol": symbol, "reason": str(exc)[:160]},
                            )
                            continue
                        if symbol not in replay_tasks or replay_tasks[symbol].done():
                            replay_after = getattr(self, "_history_replay_after", {})
                            if time.monotonic() >= replay_after.get(symbol, 0):
                                replay_after[symbol] = time.monotonic() + 300
                                self._history_replay_after = replay_after
                                replay_tasks[symbol] = asyncio.create_task(
                                    self.replay_missing_candles(symbol, int(epoch), url)
                                )
                        if layer and payload:
                            await layer.group_send(
                                f"algobot-market-{symbol}",
                                {"type": "broker.event", "event_type": "market.tick", "payload": payload},
                            )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                connected_for = time.monotonic() - connected_at if connected_at is not None else 0.0
                if connected_for >= stable_connection_seconds:
                    reconnect_delay = 2
                logger.warning(
                    "deriv_market_stream_reconnecting",
                    extra={"error_type": type(exc).__name__, "retry_in": reconnect_delay},
                )
                await asyncio.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2, 30)
            finally:
                for task in replay_tasks.values():
                    if not task.done():
                        task.cancel()
                if replay_tasks:
                    await asyncio.gather(*replay_tasks.values(), return_exceptions=True)

    @staticmethod
    def ingest(tick):
        return MarketDataService().tick_service.ingest({
            "symbol": tick.get("symbol"),
            "quote": tick.get("quote"),
            "bid": tick.get("bid"),
            "ask": tick.get("ask"),
            "epoch": tick.get("epoch"),
            "volume": tick.get("volume", 0),
        })
