"""DRF throttles backed by AlgoBot's shared PostgreSQL cache.

A bounded process-local emergency bucket keeps requests available if the
database cache is temporarily unavailable. No external cache service is used.
"""
from __future__ import annotations

import logging
from time import monotonic

from django.core.cache.backends.locmem import LocMemCache
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

logger = logging.getLogger(__name__)
_fallback_cache = LocMemCache("algobot-throttle-fallback", {})
_CACHE_FAILURE_COOLDOWN_SECONDS = 120.0
_cache_unavailable_until = 0.0


class _DatabaseCacheResilientThrottleMixin:
    def _allow_with_cache(self, request, cache):
        self.key = self.get_cache_key(request, self.view)
        if self.key is None:
            return True
        self.history = cache.get(self.key, [])
        self.now = self.timer()
        while self.history and self.history[-1] <= self.now - self.duration:
            self.history.pop()
        if len(self.history) >= self.num_requests:
            return False
        self.history.insert(0, self.now)
        cache.set(self.key, self.history, self.duration)
        return True

    def allow_request(self, request, view):
        global _cache_unavailable_until
        self.view = view
        if monotonic() < _cache_unavailable_until:
            return self._allow_with_cache(request, _fallback_cache)
        try:
            allowed = super().allow_request(request, view)
            _cache_unavailable_until = 0.0
            return allowed
        except Exception as exc:
            now = monotonic()
            was_open = now >= _cache_unavailable_until
            _cache_unavailable_until = now + _CACHE_FAILURE_COOLDOWN_SECONDS
            if was_open:
                logger.warning(
                    "database_cache_throttle_unavailable",
                    extra={
                        "throttle": self.__class__.__name__,
                        "fallback_cooldown_seconds": _CACHE_FAILURE_COOLDOWN_SECONDS,
                        "error_type": type(exc).__name__,
                    },
                )
            return self._allow_with_cache(request, _fallback_cache)


class ResilientAnonRateThrottle(_DatabaseCacheResilientThrottleMixin, AnonRateThrottle):
    """Anonymous request throttle with a local emergency fallback."""


class ResilientUserRateThrottle(_DatabaseCacheResilientThrottleMixin, UserRateThrottle):
    """Authenticated request throttle with a local emergency fallback."""
