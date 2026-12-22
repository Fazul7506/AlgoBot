from datetime import timedelta
from unittest.mock import Mock, patch

from django.test import TestCase
from django.utils import timezone

from apps.core.job_queue import PERIODIC_TASKS
from apps.core.models import DurableJob
from apps.ai_engine.tasks import run_manual_training
from apps.core.management.commands import run_job_runtime


class DurableJobQueueTests(TestCase):
    def test_task_dispatch_persists_a_database_job(self):
        job = run_manual_training.apply_async(
            args=(17, 23, "R_10", "M1", 0.52, 8.0),
        )
        stored = DurableJob.objects.get(pk=job.pk)
        self.assertEqual(stored.status, "pending")
        self.assertEqual(stored.task_name, "apps.ai_engine.tasks.run_manual_training")
        self.assertEqual(stored.payload["args"], [17, 23, "R_10", "M1", 0.52, 8.0])

    def test_countdown_is_persisted_as_a_schedule_time(self):
        before = timezone.now()
        job = run_manual_training.apply_async(args=(17, 23), countdown=90)
        self.assertGreaterEqual(job.scheduled_at, before + timedelta(seconds=89))
        self.assertLessEqual(job.scheduled_at, before + timedelta(seconds=91))

    def test_worker_executes_a_persisted_registered_task(self):
        from apps.core.management.commands.run_job_runtime import Command

        job = DurableJob.objects.create(
            task_name="apps.ai_engine.tasks.compare_champion_challenger",
            payload={"args": [], "kwargs": {}},
        )
        claimed = Command()._claim("test-worker")
        self.assertEqual(claimed.pk, job.pk)
        Command()._execute(claimed)
        job.refresh_from_db()
        self.assertEqual(job.status, "succeeded")
        self.assertEqual(job.result["status"], "no_comparable_models")

    def test_periodic_runtime_preserves_operational_jobs_without_training_autoruns(self):
        scheduled = {name for name, _interval, _kwargs in PERIODIC_TASKS}
        self.assertIn("apps.execution.tasks.process_execution_queue", scheduled)
        self.assertIn("apps.backtesting.tasks.reconcile_backtest_queue", scheduled)
        self.assertIn("apps.ai_engine.tasks.check_model_degradation", scheduled)
        self.assertFalse(any("train" in name for name in scheduled))



class DurableWorkerConnectionLifecycleTests(TestCase):
    def test_worker_releases_idle_connections_but_preserves_atomic_transactions(self):
        idle = Mock(in_atomic_block=False)
        transactional = Mock(in_atomic_block=True)
        with patch.object(run_job_runtime.connections, "all", return_value=[idle, transactional]):
            run_job_runtime._release_idle_database_connections()
        idle.close.assert_called_once_with()
        transactional.close.assert_not_called()
