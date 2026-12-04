import json
from unittest.mock import Mock, patch

from django.test import RequestFactory, SimpleTestCase

from apps.automation.cloudflare_hooks import cloudflare_task_dispatch


class CloudflareTaskDispatchTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()
        self.headers = {"HTTP_AUTHORIZATION": "Bearer test-secret"}

    @staticmethod
    def set_worker_available(celery):
        celery.control.inspect.return_value.ping.return_value = {
            "celery@worker-1": {"ok": "pong"}
        }
        celery.control.inspect.return_value.active_queues.return_value = {
            "celery@worker-1": [{"name": "celery"}]
        }

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.cache")
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_valid_allowlisted_task_is_queued(self, celery, cache):
        cache.add.return_value = True
        self.set_worker_available(celery)
        celery.send_task.return_value = Mock(id="celery-task-123")
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-data-health-every-15-minutes",
                "task": "apps.ai_engine.tasks.check_ai_data_health",
                "kwargs": {"timeframe": "M1"},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.content)["status"], "queued")
        celery.send_task.assert_called_once_with(
            "apps.ai_engine.tasks.check_ai_data_health",
            kwargs={"timeframe": "M1"},
            queue="celery",
        )


    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.cache")
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_dispatch_fails_closed_without_worker_and_does_not_ack_task(self, celery, cache):
        celery.control.inspect.return_value.ping.return_value = {}
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-data-health-every-15-minutes",
                "task": "apps.ai_engine.tasks.check_ai_data_health",
                "kwargs": {"timeframe": "M1"},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)["status"], "celery_worker_unavailable")
        cache.add.assert_not_called()
        celery.send_task.assert_not_called()

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_oversized_task_dispatch_payload_is_rejected(self):
        from apps.automation.cloudflare_hooks import MAX_TASK_DISPATCH_BODY_BYTES

        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=b"x" * (MAX_TASK_DISPATCH_BODY_BYTES + 1),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 413)

    def test_missing_token_is_rejected(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data="{}",
            content_type="application/json",
        )
        with patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": ""}):
            response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 401)

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_unapproved_task_is_rejected(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "arbitrary",
                "task": "os.system",
                "kwargs": {},
                "scheduled_minute": 10,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 400)

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.cache")
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_queue_redelivery_is_idempotently_accepted(self, celery, cache):
        cache.add.return_value = False
        self.set_worker_available(celery)
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-data-health-every-15-minutes",
                "task": "apps.ai_engine.tasks.check_ai_data_health",
                "kwargs": {"timeframe": "M1"},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 202)
        self.assertEqual(json.loads(response.content)["status"], "duplicate")
        celery.send_task.assert_not_called()

    def test_unhashable_task_name_is_rejected(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-data-health-every-15-minutes",
                "task": ["apps.ai_engine.tasks.check_ai_data_health"],
                "kwargs": {},
                "scheduled_minute": 10,
            }),
            content_type="application/json",
            **self.headers,
        )
        with patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"}):
            response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 400)

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_schedule_cannot_dispatch_a_different_allowlisted_task(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-data-health-every-15-minutes",
                "task": "apps.execution.process_execution_queue",
                "kwargs": {"batch_size": 10},
                "scheduled_minute": 10,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 400)

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.cache")
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_ai_training_is_dispatched_through_unified_allowlist(self, celery, cache):
        cache.add.return_value = True
        self.set_worker_available(celery)
        celery.send_task.return_value = Mock(id="celery-ai-training")
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-training-every-6-hours",
                "task": "apps.ai_engine.tasks.scheduled_ai_training",
                "kwargs": {"timeframe": "M1", "min_accuracy": 0.52},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 202)
        celery.send_task.assert_called_once_with(
            "apps.ai_engine.tasks.scheduled_ai_training",
            kwargs={"timeframe": "M1", "min_accuracy": 0.52},
            queue="celery",
        )

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_ai_training_rejects_out_of_range_min_accuracy(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "ai-training-every-6-hours",
                "task": "apps.ai_engine.tasks.scheduled_ai_training",
                "kwargs": {"timeframe": "M1", "min_accuracy": 2.0},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 400)


    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.cache")
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_backtest_queue_recovery_schedule_is_allowlisted_and_bounded(self, celery, cache):
        cache.add.return_value = True
        self.set_worker_available(celery)
        celery.send_task.return_value = Mock(id="backtest-recovery-task")
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "backtest-queue-recovery-every-minute",
                "task": "apps.backtesting.tasks.reconcile_backtest_queue",
                "kwargs": {"limit": 50, "pending_after_seconds": 300, "running_after_seconds": 3600},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 202)
        celery.send_task.assert_called_once_with(
            "apps.backtesting.tasks.reconcile_backtest_queue",
            kwargs={"limit": 50, "pending_after_seconds": 300, "running_after_seconds": 3600},
            queue="celery",
        )

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_backtest_queue_recovery_rejects_unsafe_retry_windows(self):
        request = self.factory.post(
            "/api/internal/cloudflare/task-dispatch/",
            data=json.dumps({
                "schedule_id": "backtest-queue-recovery-every-minute",
                "task": "apps.backtesting.tasks.reconcile_backtest_queue",
                "kwargs": {"limit": 50, "pending_after_seconds": 1, "running_after_seconds": 3600},
                "scheduled_minute": 29_999_999,
            }),
            content_type="application/json",
            **self.headers,
        )
        response = cloudflare_task_dispatch(request)
        self.assertEqual(response.status_code, 400)



class CloudflareTaskDispatchHealthTests(SimpleTestCase):
    def setUp(self):
        self.factory = RequestFactory()

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_health_reports_ready_when_a_celery_worker_responds(self, celery):
        celery.control.inspect.return_value.ping.return_value = {"celery@worker-1": {"ok": "pong"}}
        celery.control.inspect.return_value.active_queues.return_value = {
            "celery@worker-1": [{"name": "celery"}]
        }
        request = self.factory.get(
            "/api/internal/cloudflare/task-dispatch/health/",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )
        from apps.automation.cloudflare_hooks import cloudflare_task_dispatch_health
        response = cloudflare_task_dispatch_health(request)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(json.loads(response.content), {"status": "ready", "worker_count": 1})
        celery.control.inspect.assert_called_once_with(timeout=2.0)

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_health_fails_closed_when_no_celery_worker_responds(self, celery):
        celery.control.inspect.return_value.ping.return_value = {}
        request = self.factory.get(
            "/api/internal/cloudflare/task-dispatch/health/",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )
        from apps.automation.cloudflare_hooks import cloudflare_task_dispatch_health
        response = cloudflare_task_dispatch_health(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)["status"], "celery_worker_unavailable")

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    @patch("apps.automation.cloudflare_hooks.current_app")
    def test_health_fails_closed_when_worker_does_not_consume_dispatch_queue(self, celery):
        celery.control.inspect.return_value.ping.return_value = {
            "celery@worker-1": {"ok": "pong"}
        }
        celery.control.inspect.return_value.active_queues.return_value = {
            "celery@worker-1": [{"name": "market-data"}]
        }
        request = self.factory.get(
            "/api/internal/cloudflare/task-dispatch/health/",
            HTTP_AUTHORIZATION="Bearer test-secret",
        )
        from apps.automation.cloudflare_hooks import cloudflare_task_dispatch_health
        response = cloudflare_task_dispatch_health(request)
        self.assertEqual(response.status_code, 503)
        self.assertEqual(json.loads(response.content)["status"], "celery_worker_unavailable")

    @patch.dict("os.environ", {"CLOUDFLARE_TASK_DISPATCH_TOKEN": "test-secret"})
    def test_health_requires_dispatch_token(self):
        request = self.factory.get("/api/internal/cloudflare/task-dispatch/health/")
        from apps.automation.cloudflare_hooks import cloudflare_task_dispatch_health
        response = cloudflare_task_dispatch_health(request)
        self.assertEqual(response.status_code, 401)
