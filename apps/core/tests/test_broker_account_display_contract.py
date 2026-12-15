from pathlib import Path

from django.test import SimpleTestCase


ROOT = Path(__file__).resolve().parents[3]


class BrokerAccountDisplayContractTests(SimpleTestCase):
    def test_topbar_keeps_account_choices_visible_without_active_selection(self):
        source = (ROOT / "static/js/topbar_security_controls.js").read_text(encoding="utf-8")
        self.assertIn("const eligible = accounts.filter(account => account?.id)", source)
        self.assertIn("eligible.length ? 'Select Deriv account' : 'No active account'", source)
        self.assertIn("data-topbar-select-account", source)

    def test_topbar_and_terminal_use_broker_reported_currency(self):
        topbar = (ROOT / "static/js/topbar_security_controls.js").read_text(encoding="utf-8")
        terminal = (ROOT / "static/js/trading_terminal.js").read_text(encoding="utf-8")
        money = (ROOT / "static/js/core/money_display.js").read_text(encoding="utf-8")
        self.assertIn("account?.currency || account?.credentials?.currency", topbar)
        self.assertIn("a.currency||''", terminal)
        self.assertIn("currency = DEFAULT_CURRENCY", money)
        self.assertNotIn("const CURRENCY = 'USD'", money)
