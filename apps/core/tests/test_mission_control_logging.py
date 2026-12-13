import logging
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.core.middleware.mission_control import MissionControlRequestLoggingMiddleware


class MissionControlRequestLoggingTests(SimpleTestCase):
    def _run(self, status_code, elapsed_ms, path="/api/brokers/accounts/"):
        request = SimpleNamespace(
            path_info=path,
            method="GET",
            request_id="test-request",
            headers={},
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
