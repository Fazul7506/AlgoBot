"""Bounded broker-agent provider attempts; no live requests or code execution."""
import json
from unittest.mock import Mock, patch

from django.test import SimpleTestCase

from apps.brokers.integration_agent import BrokerIntegrationAgent, BrokerIntegrationAgentError


DOCS = "Official API documentation summary. " * 5


class BrokerIntegrationAgentProviderLimitTests(SimpleTestCase):
    def setUp(self):
        self.env = patch.dict(
            "os.environ",
            {
                "OPENAI_API_KEY": "openai-test-key",
                "NVIDIA_API_KEY": "nvidia-test-key",
                "OPENROUTER_API_KEY": "openrouter-test-key",
                "GROQ_API_KEY": "groq-test-key",
                "GEMINI_API_KEY": "gemini-test-key",
                "CEREBRAS_API_KEY": "cerebras-test-key",
            },
            clear=True,
        )
        self.env.start()
        self.addCleanup(self.env.stop)

    @staticmethod
    def response(status, payload=None, text=""):
        response = Mock()
        response.status_code = status
        response.ok = 200 <= status < 300
        response.content = json.dumps(payload or {}).encode()
        response.text = text
        response.headers = {}
        response.json.return_value = payload or {}
        return response

    def test_one_provider_attempt_only_no_retry_or_fallback_chain(self):
        with patch("apps.brokers.ai_provider_utils.requests.request") as post:
            post.return_value = self.response(429, text="private provider response")
            with self.assertRaises(BrokerIntegrationAgentError) as raised:
                BrokerIntegrationAgent().generate(
                    broker_slug="test_broker",
                    provider_name="Test Broker",
                    api_docs=DOCS,
                )

        self.assertEqual(post.call_count, 1)
        self.assertEqual(post.call_args.args[1], "https://api.openai.com/v1/responses")
        self.assertEqual(post.call_args.kwargs["timeout"], 20)
        self.assertIn("HTTP 429", str(raised.exception))
        self.assertNotIn("private provider response", str(raised.exception))
        self.assertNotIn("openai-test-key", str(raised.exception))

    def test_malformed_provider_response_does_not_fall_through_or_leak_body(self):
        with patch("apps.brokers.ai_provider_utils.requests.request") as post:
            post.return_value = self.response(200, {"output_text": "not-json-secret"})
            with self.assertRaises(BrokerIntegrationAgentError) as raised:
                BrokerIntegrationAgent().generate(
                    broker_slug="test_broker",
                    provider_name="Test Broker",
                    api_docs=DOCS,
                )

        self.assertEqual(post.call_count, 1)
        self.assertNotIn("not-json-secret", str(raised.exception))

    def test_missing_all_provider_keys_reports_configuration_help(self):
        with patch.dict("os.environ", {}, clear=True):
            with self.assertRaisesRegex(BrokerIntegrationAgentError, "No AI provider is configured"):
                BrokerIntegrationAgent().generate(
                    broker_slug="test_broker",
                    provider_name="Test Broker",
                    api_docs=DOCS,
                )
