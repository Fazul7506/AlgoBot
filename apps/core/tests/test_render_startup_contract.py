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
        self.assertIn("daphne --bind 0.0.0.0 --port $PORT deriv_platform.asgi:application", procfile)
        self.assertIn("daphne", requirements)
        self.assertTrue(asgi_entrypoint.is_file())
