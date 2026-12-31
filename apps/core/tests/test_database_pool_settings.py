"""Regression tests for bounded PostgreSQL connection-pool sizing."""

from unittest.mock import patch

from django.test import SimpleTestCase

from config.settings.database import _database_pool_options


class DatabasePoolSettingsTests(SimpleTestCase):
    def test_production_web_pool_has_bounded_default_capacity(self):
        with (
            patch("config.settings.database.env_bool", return_value=True),
            patch(
                "config.settings.database.env",
                side_effect=lambda name, default: default,
            ),
        ):
            options = _database_pool_options(
                "postgresql://app:secret@db.example.supabase.co:5432/postgres"
            )

        self.assertEqual(options["pool"]["min_size"], 1)
        self.assertEqual(options["pool"]["max_size"], 10)
        self.assertEqual(options["pool"]["timeout"], 15)
        self.assertIs(options["server_side_binding"], False)

    def test_explicit_pool_capacity_override_is_respected(self):
        def configured_env(name, default):
            return "6" if name == "DB_POOL_MAX_SIZE" else default

        with (
            patch("config.settings.database.env_bool", return_value=True),
            patch("config.settings.database.env", side_effect=configured_env),
        ):
            options = _database_pool_options(
                "postgresql://app:secret@db.example.supabase.co:5432/postgres"
            )

        self.assertEqual(options["pool"]["max_size"], 6)

    def test_pool_is_disabled_when_not_configured(self):
        with patch("config.settings.database.env_bool", return_value=False):
            self.assertEqual(
                _database_pool_options(
                    "postgresql://app:secret@db.example.supabase.co:5432/postgres"
                ),
                {},
            )
