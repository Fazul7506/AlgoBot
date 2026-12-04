from pathlib import Path

from django.test import SimpleTestCase


ROOT = Path(__file__).resolve().parents[2]


class WorkerlessRenderRuntimeContractTests(SimpleTestCase):
    def test_render_defines_only_the_web_service(self):
        blueprint = (ROOT / "render.yaml").read_text(encoding="utf-8")
        web_script = (ROOT / "deploy" / "web" / "start.sh").read_text(encoding="utf-8")
        self.assertNotIn("\\n  - type: worker\\n", blueprint)
        self.assertIn("bash deploy/web/start.sh", blueprint)
        self.assertIn("daphne --bind 0.0.0.0", web_script)
        self.assertNotIn("celery -A deriv_platform.celery", web_script)
        self.assertNotIn("run_market_stream", web_script)

    def test_external_worker_runtime_owns_background_responsibilities(self):
        compose = (ROOT / "deploy" / "external-worker" / "compose.yaml").read_text(encoding="utf-8")
        dockerfile = (ROOT / "deploy" / "external-worker" / "Dockerfile").read_text(encoding="utf-8")
        script = (ROOT / "deploy" / "external-worker" / "start.sh").read_text(encoding="utf-8")
        env_example = (ROOT / "deploy" / "external-worker" / "worker.env.example").read_text(encoding="utf-8")

        self.assertIn("algobot-worker:", compose)
        self.assertIn("restart: unless-stopped", compose)
        self.assertIn("deploy/external-worker/Dockerfile", compose)
        self.assertIn("ENTRYPOINT [\\"/usr/local/bin/algobot-worker-start\\"]", dockerfile)
        for command in (
            "celery -A deriv_platform.celery beat",
            "celery -A deriv_platform.celery worker",
            "python manage.py run_market_stream",
        ):
            with self.subTest(command=command):
                self.assertIn(command, script)
        self.assertIn("trap cleanup EXIT INT TERM", script)
        self.assertIn("CLOUDFLARE_SCHEDULER_ACTIVE", script)
        self.assertIn("CLOUDFLARE_MARKET_STREAM_ACTIVE", script)
        self.assertIn("DB_POOL_MAX_SIZE=1", env_example)
