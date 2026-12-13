from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from apps.ai_engine.models import TrainingJob
from apps.market_data.models import MarketSymbol
from unittest.mock import patch
from django.utils import timezone


class ManualAITrainingPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="training-admin", email="training-admin@example.test", password="test-password-123",
        )

    def test_training_page_is_available_to_administrators(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("ai_training_page"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Start manual training")
        self.assertContains(response, "Administrator workspace")
        self.assertContains(response, "All active tradable instruments")
        self.assertContains(response, "Model accuracy")
        self.assertContains(response, "round_trip_cost_bps")

    def test_training_page_rejects_staff_who_are_not_administrators(self):
        staff_user = get_user_model().objects.create_user(
            username="staff-user", password="test-password-123", is_staff=True,
        )
        self.client.force_login(staff_user)
        response = self.client.get(reverse("ai_training_page"))
        self.assertEqual(response.status_code, 302)

    def test_training_page_rejects_ordinary_users(self):
        ordinary_user = get_user_model().objects.create_user(
            username="ordinary-user", password="test-password-123", is_staff=False,
        )
        self.client.force_login(ordinary_user)
        response = self.client.get(reverse("ai_training_page"))
        self.assertEqual(response.status_code, 302)

    @patch("apps.ai_engine.tasks.run_manual_training.delay")
    def test_training_post_rejects_market_not_in_canonical_catalogue(self, train):
        self.client.force_login(self.user)
        response = self.client.post(reverse("ai_training_page"), {
            "symbol": "NOT_A_REAL_MARKET", "timeframe": "M1", "min_accuracy": "0.52",
        })
        self.assertRedirects(response, reverse("ai_training_page"))
        train.assert_not_called()

    @patch("apps.ai_engine.tasks.run_manual_training.delay")
    def test_manual_submission_runs_all_active_catalogue_markets(self, train):
        self.client.force_login(self.user)
        MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        MarketSymbol.objects.create(
            symbol="R_25", display_name="Volatility 25 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        response = self.client.post(reverse("ai_training_page"), {
            "symbol": "__ALL__", "timeframe": "M5", "min_accuracy": "55", "round_trip_cost_bps": "8.5",
        })
        self.assertRedirects(response, reverse("ai_training_page"))
        job = TrainingJob.objects.get(user=self.user)
        train.assert_called_once_with(job.pk, self.user.pk, None, "M5", 0.55, 8.5)
        self.assertEqual(job.status, "pending")
        self.assertEqual(job.metrics["symbols_total"], 2)

    @patch("apps.ai_engine.tasks.run_manual_training.delay")
    def test_manual_submission_runs_only_selected_catalogue_market(self, train):
        self.client.force_login(self.user)
        MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        response = self.client.post(reverse("ai_training_page"), {
            "symbol": "R_10", "timeframe": "M5", "min_accuracy": "60", "round_trip_cost_bps": "8",
        })
        self.assertRedirects(response, reverse("ai_training_page"))
        job = TrainingJob.objects.get(user=self.user)
        train.assert_called_once_with(job.pk, self.user.pk, "R_10", "M5", 0.60, 8.0)
        self.assertEqual(job.status, "pending")

    @patch("apps.ai_engine.tasks.run_manual_training.delay")
    def test_manual_submission_rejects_accuracy_outside_slider_bounds(self, train):
        self.client.force_login(self.user)
        MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        for invalid_accuracy in ("49", "61", "0.49", "0.61"):
            with self.subTest(min_accuracy=invalid_accuracy):
                response = self.client.post(reverse("ai_training_page"), {
                    "symbol": "R_10", "timeframe": "M1",
                    "min_accuracy": invalid_accuracy, "round_trip_cost_bps": "8",
                })
                self.assertRedirects(response, reverse("ai_training_page"))
        train.assert_not_called()
        self.assertFalse(TrainingJob.objects.filter(user=self.user).exists())

    def test_celery_beat_does_not_schedule_model_training(self):
        from deriv_platform.celery import app

        scheduled_tasks = {
            entry.get("task") for entry in app.conf.beat_schedule.values()
        }
        self.assertFalse(any("train" in task for task in scheduled_tasks if task))

    def test_training_status_is_admin_only_and_user_scoped(self):
        job = TrainingJob.objects.create(
            user=self.user, status="running", started_at=timezone.now(),
            metrics={"progress_percent": 40, "completed_symbols": 2, "symbols_total": 5, "trained": 2, "skipped": 0},
        )
        self.client.force_login(self.user)
        response = self.client.get(reverse("ai_training_status"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["progress_percent"], 40)
        self.assertEqual(response.json()["id"], job.pk)

    @patch("apps.ai_engine.training.MarketModelTrainer.train_symbol", return_value={"accuracy": 0.56, "expectancy": 0.01})
    def test_manual_batch_task_records_progress_for_every_active_instrument(self, train_symbol):
        from apps.ai_engine.tasks import run_manual_training

        MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        MarketSymbol.objects.create(
            symbol="R_25", display_name="Volatility 25 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        job = TrainingJob.objects.create(
            user=self.user, status="pending", started_at=timezone.now(), metrics={"mode": "manual"},
        )
        result = run_manual_training.apply(
            args=[job.pk, self.user.pk, None, "M1", 0.52, 8.0], throw=True,
        ).get()
        job.refresh_from_db()
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["trained"], 2)
        self.assertEqual(job.status, "completed")
        self.assertEqual(job.metrics["progress_percent"], 100)
        self.assertEqual(set(job.metrics["results"]), {"R_10", "R_25"})
        self.assertEqual(train_symbol.call_count, 2)
