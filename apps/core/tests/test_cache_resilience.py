"""Regression tests for the PostgreSQL-backed cache configuration."""

from django.test import SimpleTestCase

from config.settings.cache import (
    CACHES,
    DATABASE_CACHE_TABLE,
    DJANGO_TESTING,
    USE_REDIS,
)


class DatabaseCacheSettingsTests(SimpleTestCase):
    def test_external_redis_is_disabled(self):
        self.assertIs(USE_REDIS, False)

    def test_cache_table_has_a_stable_name(self):
        self.assertEqual(DATABASE_CACHE_TABLE, "algobot_cache")

    def test_test_runs_use_an_isolated_in_memory_cache(self):
        self.assertTrue(DJANGO_TESTING)
        self.assertEqual(
            CACHES["default"]["BACKEND"],
            "django.core.cache.backends.locmem.LocMemCache",
        )

