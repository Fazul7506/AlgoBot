from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase

from apps.risk.engine import RiskEngine


class ExecutionControlRiskGateTests(SimpleTestCase):
    def evaluate(self, *, shadow=True, paused=False, emergency=False, mode="manual_command"):
        order = SimpleNamespace(
            pk=1, direction="BUY", stake=Decimal("1"),
            validation_context={"execution_mode": mode},
            routing_context={},
        )
        control = SimpleNamespace(
            shadow_mode=shadow,
            pause_new_entries=paused,
            emergency_kill_switch=emergency,
        )
        with (
            patch("apps.risk.engine.ExecutionControl.global_control", return_value=control),
            patch("apps.risk.engine.RiskValidator.validate_order"),
            patch("apps.risk.engine.ExecutionRiskFirewall.evaluate", return_value=[]),
            patch("apps.risk.engine.RiskService.score", return_value=0),
            patch("apps.risk.engine.RiskRepository.assess", side_effect=lambda order, score, approved, reason, adjusted: SimpleNamespace(approved=approved, rejection_reason=reason)),
        ):
            return RiskEngine().evaluate_order(order)

    def test_shadow_mode_blocks_ai_strategy_entries_but_not_manual_orders(self):
        ai_assessment = self.evaluate(shadow=True, mode="strategy_auto")
        manual_assessment = self.evaluate(shadow=True, mode="manual_command")
        self.assertFalse(ai_assessment.approved)
        self.assertIn("Shadow mode", ai_assessment.rejection_reason)
        self.assertTrue(manual_assessment.approved)

    def test_shadow_mode_blocks_ai_assisted_manual_workflow_too(self):
        order = SimpleNamespace(
            pk=1, direction="BUY", stake=Decimal("1"),
            validation_context={},
            routing_context={"ai_assisted": True},
        )
        control = SimpleNamespace(shadow_mode=True, pause_new_entries=False, emergency_kill_switch=False)
        with (
            patch("apps.risk.engine.ExecutionControl.global_control", return_value=control),
            patch("apps.risk.engine.RiskValidator.validate_order"),
            patch("apps.risk.engine.ExecutionRiskFirewall.evaluate", return_value=[]),
            patch("apps.risk.engine.RiskService.score", return_value=0),
            patch("apps.risk.engine.RiskRepository.assess", side_effect=lambda order, score, approved, reason, adjusted: SimpleNamespace(approved=approved, rejection_reason=reason)),
        ):
            assessment = RiskEngine().evaluate_order(order)
        self.assertFalse(assessment.approved)
        self.assertIn("Shadow mode", assessment.rejection_reason)

    def test_pause_new_entries_blocks_manual_and_ai_entries(self):
        for mode in ("manual_command", "strategy_auto"):
            assessment = self.evaluate(paused=True, mode=mode)
            self.assertFalse(assessment.approved)
            self.assertIn("paused", assessment.rejection_reason)

    def test_emergency_kill_switch_blocks_all_new_entries(self):
        for mode in ("manual_command", "strategy_auto"):
            assessment = self.evaluate(emergency=True, mode=mode)
            self.assertFalse(assessment.approved)
            self.assertIn("Emergency kill switch", assessment.rejection_reason)


class ExecutionRiskFirewallSnapshotTests(SimpleTestCase):
    def setUp(self):
        self.profile = SimpleNamespace(
            max_risk_per_trade=Decimal("0.02"),
            max_open_positions=2,
            max_exposure=Decimal("0.35"),
            max_daily_loss=Decimal("0.04"),
            max_daily_profit=Decimal("0.06"),
            max_drawdown=Decimal("0.10"),
        )

    def evaluate(self, **overrides):
        values = {
            "balance": "1000", "currency": "USD", "stake": "10",
            "profile": self.profile, "open_positions": [],
            "settled_today": [], "recent_settlements": [],
            "max_consecutive_losses": 0, "max_stake_limit": None,
            "unreconciled_position_count": 0, "snapshot_age_seconds": 1,
            "max_snapshot_age_seconds": 120, "equity": None, "broker_latency_ms": 100,
            "max_latency_ms": 1000,
        }
        values.update(overrides)
        from apps.risk.firewall import ExecutionRiskFirewall
        return ExecutionRiskFirewall._evaluate_snapshot(**values)

    def test_rejects_stake_above_profile_per_trade_limit(self):
        self.assertIn("max_risk_per_trade_exceeded", self.evaluate(stake="25"))

    def test_rejects_exposure_above_account_limit(self):
        open_positions = [
            {"currency": "USD", "stake": "200"},
            {"currency": "USD", "stake": "150"},
        ]
        self.assertIn("max_account_exposure_exceeded", self.evaluate(open_positions=open_positions))

    def test_rejects_session_loss_using_broker_settlements(self):
        settled = [{"currency": "USD", "profit": "-45"}]
        self.assertIn("max_session_loss_reached", self.evaluate(settled_today=settled))

    def test_rejects_consecutive_losses_and_excessive_broker_latency(self):
        losses = [{"currency": "USD", "profit": "-1"}] * 3
        reasons = self.evaluate(
            recent_settlements=losses, max_consecutive_losses=3,
            broker_latency_ms=1500,
        )
        self.assertIn("max_consecutive_losses_reached", reasons)
        self.assertIn("broker_api_latency_exceeded", reasons)

    def test_blocks_unreconciled_broker_positions_and_operator_stake_cap(self):
        reasons = self.evaluate(
            unreconciled_position_count=1, max_stake_limit="5",
        )
        self.assertIn("broker_position_state_unreconciled", reasons)
        self.assertIn("max_stake_limit_exceeded", reasons)

    def test_blocks_stale_account_snapshot_and_broker_reported_drawdown(self):
        stale = self.evaluate(snapshot_age_seconds=180)
        drawdown = self.evaluate(equity="900")
        self.assertIn("broker_account_snapshot_stale", stale)
        self.assertIn("max_account_drawdown_reached", drawdown)

    def test_never_combines_unknown_or_different_currencies(self):
        positions = [{"currency": "KES", "stake": "100"}]
        self.assertIn("open_position_exposure_unverifiable", self.evaluate(open_positions=positions))
        self.assertIn("broker_account_currency_unavailable", self.evaluate(currency=""))
