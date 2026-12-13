from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from apps.core.account_context import SESSION_KEY, _resolve_active_account


class SelectedAccountIdentityTests(SimpleTestCase):
    def test_selected_account_remains_visible_when_live_connection_is_degraded(self):
        account = SimpleNamespace(
            pk=9,
            is_connection_eligible=False,
            last_synced_at=None,
            broker=SimpleNamespace(broker_type="deriv"),
        )
        queryset = MagicMock()
        queryset.select_related.return_value = queryset
        queryset.filter.return_value = queryset
        queryset.first.return_value = account
        session = {SESSION_KEY: 9}

        with patch("apps.core.account_context.BrokerAccount.objects.filter", return_value=queryset):
            resolved = _resolve_active_account(SimpleNamespace(pk=4), session)

        self.assertIs(resolved, account)
        self.assertEqual(session[SESSION_KEY], 9)

    def test_disabled_or_deleted_selection_is_cleared_without_fallback(self):
        queryset = MagicMock()
        queryset.select_related.return_value = queryset
        queryset.filter.return_value = queryset
        queryset.first.return_value = None
        session = {SESSION_KEY: 9}

        with patch("apps.core.account_context.BrokerAccount.objects.filter", return_value=queryset):
            resolved = _resolve_active_account(SimpleNamespace(pk=4), session)

        self.assertIsNone(resolved)
        self.assertNotIn(SESSION_KEY, session)

    def test_empty_selection_does_not_pick_an_arbitrary_account(self):
        session = {}
        with patch("apps.core.account_context.BrokerAccount.objects.filter") as query:
            resolved = _resolve_active_account(SimpleNamespace(pk=4), session)
        self.assertIsNone(resolved)
        query.assert_not_called()
