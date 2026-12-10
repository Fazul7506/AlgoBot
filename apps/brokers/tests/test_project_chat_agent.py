from unittest import TestCase
from unittest.mock import Mock, patch

from apps.brokers.project_chat_agent import ProjectChatAgent, ProjectChatAgentError


class ProjectChatAgentTests(TestCase):
    @patch("apps.brokers.ai_provider_utils.requests.request")
    def test_answers_from_user_question_and_attachment_without_repository_context(self, post):
        response = Mock()
        response.ok = True
        response.json.return_value = {"output_text": "The attached function returns world."}
        post.return_value = response

        answer = ProjectChatAgent(api_key="test-key").answer(
            "Explain this function",
            attachment_text="def hello(): return 'world'",
        )

        self.assertEqual(answer, "The attached function returns world.")
        payload = post.call_args.kwargs["json"]
        prompt = payload["input"][0]["content"][0]["text"]
        self.assertIn("def hello()", prompt)
        self.assertNotIn("repository_file_inventory", prompt)
        self.assertNotIn("source_excerpts", prompt)
        self.assertEqual(post.call_args.kwargs["timeout"], 15)

    @patch("apps.brokers.ai_provider_utils.requests.request")
    def test_forwards_supported_image_attachments_without_scanning_repository(self, post):
        response = Mock()
        response.ok = True
        response.json.return_value = {"output_text": "The image shows a dashboard."}
        post.return_value = response

        answer = ProjectChatAgent(api_key="test-key").answer(
            "Describe this screenshot",
            image_attachments=[{"name": "screen.png", "data_url": "data:image/png;base64,aGVsbG8="}],
        )

        self.assertIn("dashboard", answer)
        payload = post.call_args.kwargs["json"]["input"][0]["content"]
        self.assertEqual(payload[1]["type"], "input_image")

    @patch("apps.brokers.ai_provider_utils.requests.request")
    def test_provider_failure_is_bounded_and_does_not_retry(self, post):
        unavailable = Mock()
        unavailable.ok = False
        unavailable.status_code = 401
        post.return_value = unavailable

        with self.assertRaises(ProjectChatAgentError):
            ProjectChatAgent(api_key="openai-test-key").answer("Help me understand this issue")

        self.assertEqual(post.call_count, 1)
