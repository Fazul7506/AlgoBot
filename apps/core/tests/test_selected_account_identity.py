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

    def test_empty_selection_recovers_only_one_verified_connected_account(self):
        account = SimpleNamespace(
            pk=12,
            is_connection_eligible=True,
            last_synced_at=object(),
            broker=SimpleNamespace(broker_type="deriv"),
            account_type="demo",
        )
        queryset = MagicMock()
        queryset.select_related.return_value = queryset
        queryset.distinct.return_value = queryset
        queryset.filter.return_value = queryset
        queryset.order_by.return_value = [account]
        session = {}

        with patch("apps.core.account_context.BrokerAccount.objects.filter", return_value=queryset):
            resolved = _resolve_active_account(SimpleNamespace(pk=4), session, broker_type="deriv")

        self.assertIs(resolved, account)
        self.assertEqual(session[SESSION_KEY], account.pk)

    def test_empty_selection_does_not_choose_between_multiple_connected_accounts(self):
        accounts = [
            SimpleNamespace(pk=12, is_connection_eligible=True, last_synced_at=object(),
                             broker=SimpleNamespace(broker_type="deriv"), account_type="demo"),
            SimpleNamespace(pk=13, is_connection_eligible=True, last_synced_at=object(),
                             broker=SimpleNamespace(broker_type="deriv"), account_type="real"),
        ]
        queryset = MagicMock()
        queryset.select_related.return_value = queryset
        queryset.distinct.return_value = queryset
        queryset.filter.return_value = queryset
        queryset.order_by.return_value = accounts
        session = {}

        with patch("apps.core.account_context.BrokerAccount.objects.filter", return_value=queryset):
            resolved = _resolve_active_account(SimpleNamespace(pk=4), session, broker_type="deriv")

        self.assertIsNone(resolved)
        self.assertNotIn(SESSION_KEY, session)
