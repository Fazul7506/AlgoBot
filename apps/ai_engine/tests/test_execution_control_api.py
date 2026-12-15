import json

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import reverse

from apps.risk.models import ExecutionControl, ExecutionControlEvent


class MissionControlOperatorAPItests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            username="mission-admin", email="mission-admin@example.test", password="test-password"
        )
        self.client.force_login(self.user)

    def test_operator_control_update_is_persisted_and_audited(self):
        response = self.client.post(
            reverse("ai_mission_control_update_controls"),
            data=json.dumps({"controls": {"pause_new_entries": True}, "reason": "Operator requested pause"}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 200)
        control = ExecutionControl.objects.get(singleton_key="global")
        self.assertTrue(control.shadow_mode)
        self.assertTrue(control.pause_new_entries)
        self.assertFalse(control.emergency_kill_switch)
        event = ExecutionControlEvent.objects.get(control=control)
        self.assertEqual(event.changed_by, self.user)
        self.assertEqual(event.reason, "Operator requested pause")
        self.assertFalse(event.previous_state["pause_new_entries"])
        self.assertTrue(event.new_state["pause_new_entries"])

    def test_non_superuser_cannot_change_operator_controls(self):
        regular = get_user_model().objects.create_user(
            username="ordinary-user", password="test-password"
        )
        self.client.force_login(regular)
        response = self.client.post(
            reverse("ai_mission_control_update_controls"),
            data=json.dumps({"controls": {"emergency_kill_switch": True}}),
            content_type="application/json",
        )
        self.assertEqual(response.status_code, 302)
        self.assertFalse(ExecutionControl.objects.exists())
