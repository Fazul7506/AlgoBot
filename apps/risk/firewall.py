"""Deterministic, broker-account-scoped entry risk firewall."""
from __future__ import annotations

from decimal import Decimal, InvalidOperation

from django.conf import settings
from django.utils import timezone


def _decimal(value):
    try:
        result = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return None
    return result if result.is_finite() else None


class ExecutionRiskFirewall:
    """Enforce persisted risk-profile limits using broker-authoritative positions."""

    TERMINAL_STATES = {"closed", "expired", "sold", "settled", "won", "lost"}
    OPEN_STATES = {"open", "active", "pending"}

    @staticmethod
    def _evaluate_snapshot(
        *, balance, currency, stake, profile, open_positions,
        settled_today, recent_settlements, max_consecutive_losses=0, max_stake_limit=None,
        unreconciled_position_count=0, snapshot_age_seconds=0, max_snapshot_age_seconds=120,
        equity=None, broker_latency_ms=None, max_latency_ms=1000,
    ):
        reasons = []
        balance_value, stake_value = _decimal(balance), _decimal(stake)
        currency_value = str(currency or "").strip().upper()
        if not currency_value:
            reasons.append("broker_account_currency_unavailable")
        if balance_value is None or balance_value <= 0:
            reasons.append("broker_account_balance_unavailable")
        if stake_value is None or stake_value <= 0:
            reasons.append("invalid_order_stake")
        if snapshot_age_seconds is None or float(snapshot_age_seconds) > float(max_snapshot_age_seconds):
            reasons.append("broker_account_snapshot_stale")
        if reasons:
            return reasons

        per_trade_limit = balance_value * _decimal(profile.max_risk_per_trade)
        if stake_value > per_trade_limit:
            reasons.append("max_risk_per_trade_exceeded")
        equity_value = _decimal(equity)
        drawdown_limit = _decimal(profile.max_drawdown)
        if equity_value is not None and equity_value > 0 and drawdown_limit is not None:
            account_drawdown = max(balance_value - equity_value, Decimal("0")) / balance_value
            if account_drawdown >= drawdown_limit:
                reasons.append("max_account_drawdown_reached")
        absolute_stake_limit = _decimal(max_stake_limit)
        if absolute_stake_limit is not None and absolute_stake_limit > 0 and stake_value > absolute_stake_limit:
            reasons.append("max_stake_limit_exceeded")
        if int(unreconciled_position_count or 0) > 0:
            reasons.append("broker_position_state_unreconciled")

        if len(open_positions) >= int(profile.max_open_positions):
            reasons.append("max_open_positions_exceeded")

        open_exposure = Decimal("0")
        for position in open_positions:
            position_currency = str(position.get("currency") or "").strip().upper()
            position_stake = _decimal(position.get("stake"))
            if position_currency != currency_value or position_stake is None or position_stake < 0:
                reasons.append("open_position_exposure_unverifiable")
                break
            open_exposure += position_stake
        exposure_limit = balance_value * _decimal(profile.max_exposure)
        if open_exposure + stake_value > exposure_limit:
            reasons.append("max_account_exposure_exceeded")

        daily_pnl = Decimal("0")
        for position in settled_today:
            position_currency = str(position.get("currency") or "").strip().upper()
            profit = _decimal(position.get("profit"))
            if position_currency != currency_value or profit is None:
                reasons.append("daily_pnl_unverifiable")
                break
            daily_pnl += profit
        if daily_pnl <= -(balance_value * _decimal(profile.max_daily_loss)):
            reasons.append("max_session_loss_reached")
        if daily_pnl >= balance_value * _decimal(profile.max_daily_profit):
            reasons.append("session_profit_target_reached")

        if max_consecutive_losses > 0:
            consecutive = 0
            for position in recent_settlements:
                position_currency = str(position.get("currency") or "").strip().upper()
                profit = _decimal(position.get("profit"))
                if position_currency != currency_value or profit is None:
                    reasons.append("consecutive_loss_history_unverifiable")
                    break
                if profit < 0:
                    consecutive += 1
                else:
                    break
            if consecutive >= max_consecutive_losses:
                reasons.append("max_consecutive_losses_reached")

        if broker_latency_ms is not None:
            latency = _decimal(broker_latency_ms)
            if latency is None or latency > Decimal(str(max_latency_ms)):
                reasons.append("broker_api_latency_exceeded")
        return list(dict.fromkeys(reasons))

    def evaluate(self, order):
        from apps.brokers.models import BrokerConnection, Position
        from apps.risk.repositories import RiskRepository
        from apps.risk.constants import RULE_TYPES

        account = getattr(order, "broker_account", None) or getattr(order, "account", None)
        if account is None:
            return ["broker_account_unavailable"]
        profile = RiskRepository().profile_for_user(order.user)
        now = timezone.localtime(timezone.now())
        day_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
        positions = Position.objects.filter(account=account)
        open_rows = list(positions.filter(status__in=self.OPEN_STATES).values("currency", "stake"))
        settled_today = list(
            positions.filter(status__in=self.TERMINAL_STATES, settlement_time__isnull=False, settlement_time__gte=day_start)
            .order_by("-settlement_time").values("currency", "profit")
        )
        recent_settlements = list(
            positions.filter(status__in=self.TERMINAL_STATES, settlement_time__isnull=False)
            .order_by("-settlement_time").values("currency", "profit")[:100]
        )
        consecutive_rule = profile.rules.filter(
            enabled=True, rule_type="max_consecutive_losses"
        ).order_by("priority").first()
        max_consecutive = int(
            consecutive_rule.value if consecutive_rule
            else getattr(settings, "EXECUTION_MAX_CONSECUTIVE_LOSSES", 5)
        )
        stake_rule = profile.rules.filter(
            enabled=True, rule_type="max_stake_limit"
        ).order_by("priority").first()
        max_stake_limit = stake_rule.value if stake_rule else None
        known_states = self.OPEN_STATES | self.TERMINAL_STATES
        unreconciled_count = positions.exclude(status__in=known_states).count()
        connection = BrokerConnection.objects.filter(broker_account=account).first()
        latency = connection.latency if connection and connection.latency else None
        max_latency = int(getattr(settings, "EXECUTION_MAX_BROKER_LATENCY_MS", 1000))
        max_snapshot_age = int(getattr(settings, "BROKER_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS", 120))
        snapshot_age = (
            max(0.0, (timezone.now() - account.last_synced_at).total_seconds())
            if account.last_synced_at else None
        )
        snapshot_fields = (account.credentials or {}).get("financial_snapshot_fields", [])
        equity = account.equity if isinstance(snapshot_fields, list) and "equity" in snapshot_fields else None
        return self._evaluate_snapshot(
            balance=account.balance, currency=account.currency, stake=order.stake,
            profile=profile, open_positions=open_rows, settled_today=settled_today,
            recent_settlements=recent_settlements,
            max_consecutive_losses=max_consecutive,
            max_stake_limit=max_stake_limit,
            unreconciled_position_count=unreconciled_count,
            snapshot_age_seconds=snapshot_age,
            max_snapshot_age_seconds=max_snapshot_age,
            equity=equity,
            broker_latency_ms=latency, max_latency_ms=max_latency,
        )
