import asyncio
from pathlib import Path

from django.test import SimpleTestCase


ROOT = Path(__file__).resolve().parents[3]


class RenderStartupContractTests(SimpleTestCase):
    def test_render_starts_the_canonical_asgi_application_directly(self):
        blueprint = (ROOT / "render.yaml").read_text(encoding="utf-8")
        procfile = (ROOT / "Procfile").read_text(encoding="utf-8")
        requirements = (ROOT / "requirements" / "base.txt").read_text(encoding="utf-8")
        asgi_entrypoint = ROOT / "deriv_platform" / "asgi.py"

        expected_command = 'daphne --bind 0.0.0.0 --port "$PORT" deriv_platform.asgi:application'
        self.assertIn(expected_command, blueprint)
        self.assertIn("python manage.py run_job_runtime", blueprint)
        self.assertIn("python manage.py run_job_runtime", procfile)
        self.assertIn("daphne --bind 0.0.0.0 --port $PORT deriv_platform.asgi:application", procfile)
        self.assertIn("daphne", requirements)
        self.assertTrue(asgi_entrypoint.is_file())


    def test_head_root_probe_is_answered_without_entering_django_request_stack(self):
        from deriv_platform.asgi import RenderLivenessASGIMiddleware

        async def run():
            sent = []

            async def downstream(scope, receive, send):
                raise AssertionError("HEAD / must not enter the Django middleware stack")

            async def send(message):
                sent.append(message)

            middleware = RenderLivenessASGIMiddleware(downstream)
            await middleware(
                {"type": "http", "path": "/", "method": "HEAD", "scheme": "https"},
                lambda: None,
                send,
            )
            return sent

        sent = asyncio.run(run())
        self.assertEqual(sent[0]["status"], 200)
        self.assertIn((b"content-length", b"0"), sent[0]["headers"])
        self.assertEqual(sent[1]["body"], b"")
