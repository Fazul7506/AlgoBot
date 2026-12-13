from django.test import SimpleTestCase
from unittest.mock import patch

from rest_framework.exceptions import NotAuthenticated, ValidationError
from rest_framework.test import APIRequestFactory

from apps.core.exceptions import custom_exception_handler


class APIErrorContractTests(SimpleTestCase):
    def test_validation_errors_include_plain_language_message_and_stable_code(self):
        request = APIRequestFactory().post("/api/backtests/", {"timeframe": "unsupported"})
        response = custom_exception_handler(
            ValidationError({"timeframe": ["Choose a supported timeframe."]}),
            {"request": request, "view": object()},
        )

        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.data["error_code"], "invalid")
        self.assertIn("timeframe", response.data["user_message"])
        self.assertIn("supported timeframe", response.data["user_message"])


    @patch("apps.core.exceptions.logger.warning")
    def test_anonymous_browser_token_bootstrap_keeps_401_without_warning_telemetry(self, warning):
        request = APIRequestFactory().get("/api/auth/browser-token/")
        response = custom_exception_handler(
            NotAuthenticated(),
            {"request": request, "view": object()},
        )

        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.data["code"], "not_authenticated")
        warning.assert_not_called()
