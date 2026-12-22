"""Regression tests for Redis cache failure isolation."""

from django.test import SimpleTestCase

from config.settings.cache import REDIS_CACHE_OPTIONS


class RedisCacheResilienceSettingsTests(SimpleTestCase):
    def test_redis_connection_pool_exhaustion_does_not_fail_requests(self):
        """Redis outages/exhaustion must degrade to cache misses, not HTTP 500s."""
        self.assertIs(REDIS_CACHE_OPTIONS["IGNORE_EXCEPTIONS"], True)
        self.assertIs(REDIS_CACHE_OPTIONS["LOG_IGNORED_EXCEPTIONS"], True)

    def test_redis_cache_pool_remains_explicitly_bounded(self):
        pool_options = REDIS_CACHE_OPTIONS["CONNECTION_POOL_KWARGS"]
        self.assertGreaterEqual(pool_options["max_connections"], 1)
        self.assertEqual(pool_options["socket_connect_timeout"], 1)
        self.assertEqual(pool_options["socket_timeout"], 1)
