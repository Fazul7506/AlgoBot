"""PostgreSQL-backed cache settings for AlgoBot.

Production cache state is shared through the existing Supabase PostgreSQL
database. Test runs use an isolated in-process cache and never need a service.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

from .base import BASE_DIR
from .utils import env_bool

DJANGO_TESTING = (
    env_bool("DJANGO_TESTING", False)
    or "test" in sys.argv[1:]
    or Path(sys.argv[0]).name in {"pytest", "py.test"}
)

# Redis/Upstash is intentionally not supported by AlgoBot. The PostgreSQL cache
# table is created by Render's pre-deploy command and is shared by web/runtime
# processes without introducing another service.
USE_REDIS = False
DATABASE_CACHE_TABLE = os.getenv("DATABASE_CACHE_TABLE", "algobot_cache").strip()
if not DATABASE_CACHE_TABLE:
    raise RuntimeError("DATABASE_CACHE_TABLE cannot be empty")

CACHES = {
    "default": {
        "BACKEND": (
            "django.core.cache.backends.locmem.LocMemCache"
            if DJANGO_TESTING
            else "django.core.cache.backends.db.DatabaseCache"
        ),
        "LOCATION": "algobot-test-cache" if DJANGO_TESTING else DATABASE_CACHE_TABLE,
        "OPTIONS": {},
    }
}
