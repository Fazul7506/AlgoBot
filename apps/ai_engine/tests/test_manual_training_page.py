from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse
from apps.ai_engine.models import TrainingJob
from apps.market_data.models import MarketSymbol
from unittest.mock import patch


class ManualAITrainingPageTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            username="training-operator", password="test-password-123", is_staff=True,
        )

    def test_training_page_is_available_to_staff(self):
        self.client.force_login(self.user)
        response = self.client.get(reverse("ai_training_page"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "Start manual training")
        self.assertContains(response, "Manual control is enabled")

    def test_training_page_rejects_non_staff_users(self):
        ordinary_user = get_user_model().objects.create_user(
            username="ordinary-user", password="test-password-123", is_staff=False,
        )
        self.client.force_login(ordinary_user)
        response = self.client.get(reverse("ai_training_page"))
        self.assertEqual(response.status_code, 302)

    @patch("apps.ai_engine.views.TrainingService.train")
    def test_training_post_rejects_market_not_in_canonical_catalogue(self, train):
        self.client.force_login(self.user)
        response = self.client.post(reverse("ai_training_page"), {
            "symbol": "NOT_A_REAL_MARKET", "timeframe": "M1", "min_accuracy": "0.52",
        })
        self.assertRedirects(response, reverse("ai_training_page"))
        train.assert_not_called()

    @patch("apps.ai_engine.views.TrainingService.train")
    def test_manual_submission_runs_only_selected_catalogue_market(self, train):
        self.client.force_login(self.user)
        MarketSymbol.objects.create(
            symbol="R_10", display_name="Volatility 10 Index", market="synthetic",
            broker="deriv", is_active=True, is_tradable=True,
        )
        job = TrainingJob.objects.create(status="completed", metrics={"symbol": "R_10", "timeframe": "M5"})
        train.return_value = job
        response = self.client.post(reverse("ai_training_page"), {
            "symbol": "R_10", "timeframe": "M5", "min_accuracy": "0.60",
        })
        self.assertRedirects(response, reverse("ai_training_page"))
        train.assert_called_once_with(mode="manual", symbol="R_10", timeframe="M5", min_accuracy=0.60)
        job.refresh_from_db()
        self.assertEqual(job.user_id, self.user.pk)

    def test_celery_beat_does_not_schedule_model_training(self):
        from deriv_platform.celery import app

        scheduled_tasks = {
            entry.get("task") for entry in app.conf.beat_schedule.values()
        }
        self.assertFalse(any("train" in task for task in scheduled_tasks if task))
