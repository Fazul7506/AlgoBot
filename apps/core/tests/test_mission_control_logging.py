import logging
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.core.middleware.mission_control import ExpectedRequestNoiseFilter, MissionControlRequestLoggingMiddleware


class MissionControlRequestLoggingTests(SimpleTestCase):
    def _run(self, status_code, elapsed_ms, path="/api/brokers/accounts/"):
        request = SimpleNamespace(
            path_info=path,
            method="GET",
            request_id="test-request",
            headers={},
            user=SimpleNamespace(is_authenticated=True),
        )
        response = SimpleNamespace(status_code=status_code, data={})
        middleware = MissionControlRequestLoggingMiddleware(lambda _request: response)
        with patch("apps.core.middleware.mission_control.time.perf_counter", side_effect=[1.0, 1.0 + elapsed_ms / 1000]):
            with self.assertLogs("algobot.requests") as captured:
                middleware(request)
        return captured.records[0]

    def test_moderately_slow_success_is_info_not_warning(self):
        record = self._run(200, 1500)
        self.assertEqual(record.levelno, logging.INFO)
        self.assertEqual(record.error_category, "slow_request")

    def test_very_slow_success_remains_warning(self):
        record = self._run(200, 6000)
        self.assertEqual(record.levelno, logging.WARNING)

    def test_server_error_remains_error(self):
        record = self._run(500, 1500)
        self.assertEqual(record.levelno, logging.ERROR)

    def test_client_error_remains_warning(self):
        record = self._run(400, 100)
        self.assertEqual(record.levelno, logging.WARNING)


    def test_anonymous_browser_token_401_is_not_request_warning_telemetry(self):
        request = SimpleNamespace(
            path_info="/api/auth/browser-token/",
            method="GET",
            request_id="anonymous-bootstrap",
            headers={},
            user=SimpleNamespace(is_authenticated=False),
        )
        response = SimpleNamespace(status_code=401, data={})
        middleware = MissionControlRequestLoggingMiddleware(lambda _request: response)
        with patch("apps.core.middleware.mission_control.logger.log") as log:
            middleware(request)
        log.assert_not_called()


class ExpectedRequestNoiseFilterTests(SimpleTestCase):
    def _record(self, status_code, path):
        record = logging.LogRecord(
            "django.request", logging.WARNING, __file__, 1,
            f"HTTP failure: {path}", (), None,
        )
        record.status_code = status_code
        record.request = SimpleNamespace(
            path_info=path,
            path=path,
            user=SimpleNamespace(is_authenticated=False),
        )
        return record

    def test_known_secret_and_wordpress_probes_are_downgraded_to_info(self):
        noise_filter = ExpectedRequestNoiseFilter()
        for path in (
            "/.env", "/.env.production", "/%2eenv.backup", "/js/.env",
            "/.docker/.env", "/.aws/credentials", "/.git/config",
            "/.cursor/mcp.json", "/.claude/settings.local.json",
            "/wp-includes/wlwmanifest.xml", "//blog/wp-includes/wlwmanifest.xml",
            "/xmlrpc.php", "/application_default_credentials.json",
            "/credentials.json", "/secrets.json", "/env.txt",
            "/actuator/env", "/api/actuator/env", "/appsettings.Production.json",
            "/config/config.js", "/.gitlab-ci.yml", "/auth",
            "/static/css/base_shell.css?v=20261104-workspace-tabs1",
            "/https:/fonts.googleapis.com/css2", "/#app-content",
        ):
            with self.subTest(path=path):
                record = self._record(404, path)
                self.assertTrue(noise_filter.filter(record))
                self.assertEqual(record.levelno, logging.INFO)

    def test_unrelated_not_found_and_real_missing_static_asset_remain_warning(self):
        noise_filter = ExpectedRequestNoiseFilter()
        for path in ("/api/brokers/unknown-feature/", "/static/css/actually-missing.css"):
            with self.subTest(path=path):
                record = self._record(404, path)
                self.assertTrue(noise_filter.filter(record))
                self.assertEqual(record.levelno, logging.WARNING)

    def test_anonymous_browser_token_401_is_filtered(self):
        record = self._record(401, "/api/auth/browser-token/")
        self.assertFalse(ExpectedRequestNoiseFilter().filter(record))
