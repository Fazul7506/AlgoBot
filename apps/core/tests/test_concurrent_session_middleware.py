"""Regression coverage for concurrent browser-session invalidation."""

from unittest.mock import patch

from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase

from apps.core.middleware.concurrent_session import ConcurrentSessionMiddleware


class ConcurrentSessionMiddlewareTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.middleware = ConcurrentSessionMiddleware(lambda request: HttpResponse())

    def test_api_request_discards_response_when_session_is_deleted_concurrently(self):
        request = self.factory.get("/api/account/")
        original = HttpResponse("private authenticated content", status=200)
        with patch.object(
            SessionMiddleware,
            "process_response",
            side_effect=SessionInterrupted("session was deleted"),
        ):
            response = self.middleware.process_response(request, original)

        self.assertEqual(response.status_code, 401)
        self.assertNotIn(b"private authenticated content", response.content)
        self.assertIn(b'"code": "session_expired"', response.content)
        self.assertIn("sessionid", response.cookies)
        self.assertEqual(response.cookies["sessionid"]["max-age"], 0)

    def test_analysis_json_request_returns_unauthorized_when_session_is_deleted_concurrently(self):
        request = self.factory.get("/analysis/account-context/")
        original = HttpResponse("private authenticated content", status=200)
        with patch.object(
            SessionMiddleware,
            "process_response",
            side_effect=SessionInterrupted("session was deleted"),
        ):
            response = self.middleware.process_response(request, original)

        self.assertEqual(response.status_code, 401)
        self.assertNotIn(b"private authenticated content", response.content)
        self.assertIn(b'"code": "session_expired"', response.content)

    def test_browser_request_redirects_to_login_when_session_is_deleted_concurrently(self):
        request = self.factory.get("/auth/google/")
        original = HttpResponse("private authenticated content", status=200)
        with patch.object(
            SessionMiddleware,
            "process_response",
            side_effect=SessionInterrupted("session was deleted"),
        ):
            response = self.middleware.process_response(request, original)

        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], "/login/")
        self.assertNotIn(b"private authenticated content", response.content)
