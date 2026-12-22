"""Cache settings for AlgoBot.

Redis configuration may be supplied through the process environment or through
the local .env/.env.production files.  Only cache variables are read
from dotenv files here so loading a developer .env cannot silently switch the
database or Django environment used by management commands/tests.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from dotenv import dotenv_values

from .base import BASE_DIR
from .utils import env, env_bool


def _dotenv_value(name: str, default: str = "") -> str:
    """Return an env value, falling back to a dotenv file when unset."""
    value = os.getenv(name)
    if value is not None:
        return value

    candidates = [BASE_DIR / ".env"]
    if os.getenv("DJANGO_ENV", "").strip().lower() == "production":
        candidates.insert(0, BASE_DIR / ".env.production")

    for path in candidates:
        if path.exists():
            loaded = dotenv_values(path).get(name)
            if loaded is not None:
                return str(loaded)

    return default


REDIS_URL = _dotenv_value("REDIS_URL", "redis://localhost:6379/0")

# Django test runs must never depend on a shared/external Redis instance.
# This protects `manage.py test` and pytest even if a developer has
# USE_REDIS=true in their shell or .env. CI may set DJANGO_TESTING=true
# explicitly for commands that inspect test settings outside the test runner.
DJANGO_TESTING = (
    env_bool("DJANGO_TESTING", False)
    or "test" in sys.argv[1:]
    or Path(sys.argv[0]).name in {"pytest", "py.test"}
)
IS_PRODUCTION_RUNTIME = (
    os.getenv("DJANGO_ENV", "").strip().lower() == "production"
    or os.getenv("RENDER", "").strip().lower() == "true"
)
USE_REDIS = False if DJANGO_TESTING else (
    True
    if IS_PRODUCTION_RUNTIME
    else _dotenv_value("USE_REDIS", "false").strip().lower() in {"1", "true", "yes", "on"}
)
# Render Redis plans have finite client limits. Never let redis-py use its
# effectively-unbounded default pool, because each web/worker process can then
# consume the entire Redis client budget and take the API down before a view is
# reached (DRF throttling uses this cache during request initialization).
try:
    REDIS_CACHE_MAX_CONNECTIONS = max(1, int(_dotenv_value("REDIS_CACHE_MAX_CONNECTIONS", "4")))
except (TypeError, ValueError):
    REDIS_CACHE_MAX_CONNECTIONS = 4
try:
    REDIS_CACHE_HEALTH_CHECK_INTERVAL = max(0, int(_dotenv_value("REDIS_CACHE_HEALTH_CHECK_INTERVAL", "30")))
except (TypeError, ValueError):
    REDIS_CACHE_HEALTH_CHECK_INTERVAL = 30

# Redis is an optimization for sessions and cache data, not a hard dependency
# for serving authenticated requests. If its bounded pool is exhausted or the
# Redis service is briefly unavailable, django-redis must treat the cache
# operation as a miss/no-op so cached_db sessions can use PostgreSQL instead of
# turning the request into HTTP 500. Keep ignored failures visible in logs.
REDIS_CACHE_OPTIONS = {
    "CLIENT_CLASS": "django_redis.client.DefaultClient",
    "CONNECTION_POOL_KWARGS": {
        "socket_connect_timeout": 1,
        "socket_timeout": 1,
        "max_connections": REDIS_CACHE_MAX_CONNECTIONS,
        "retry_on_timeout": False,
        "health_check_interval": REDIS_CACHE_HEALTH_CHECK_INTERVAL,
    },
    "IGNORE_EXCEPTIONS": True,
    "LOG_IGNORED_EXCEPTIONS": True,
}

CACHES = {
    "default": {
        "BACKEND": (
            "django_redis.cache.RedisCache"
            if USE_REDIS
            else "django.core.cache.backends.locmem.LocMemCache"
        ),
        "LOCATION": REDIS_URL if USE_REDIS else "unique-deriv-platform",
        "OPTIONS": REDIS_CACHE_OPTIONS if USE_REDIS else {},
    }
}
