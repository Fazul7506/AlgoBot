from types import SimpleNamespace

from django.test import SimpleTestCase, override_settings

from apps.execution.engine import ExecutionEngine


class AIExecutionEnvironmentPolicyTests(SimpleTestCase):
    def test_demo_account_is_allowed_for_ai_assisted_execution(self):
        account = SimpleNamespace(account_type="demo")
        ExecutionEngine._assert_ai_execution_environment(account, "strategy_auto")

    def test_real_account_is_blocked_by_default_for_ai_assisted_execution(self):
        account = SimpleNamespace(account_type="real")
        with override_settings(ALLOW_AI_LIVE_TRADING=False):
            with self.assertRaisesRegex(PermissionError, "restricted to a verified demo account"):
                ExecutionEngine._assert_ai_execution_environment(account, "strategy_auto")

    def test_unknown_environment_is_blocked_for_ai_assisted_execution(self):
        account = SimpleNamespace(account_type="")
        with override_settings(ALLOW_AI_LIVE_TRADING=True):
            with self.assertRaises(PermissionError):
                ExecutionEngine._assert_ai_execution_environment(account, "strategy_auto")

    def test_live_ai_requires_explicit_separate_approval(self):
        account = SimpleNamespace(account_type="real")
        with override_settings(ALLOW_AI_LIVE_TRADING=True):
            ExecutionEngine._assert_ai_execution_environment(account, "strategy_auto")

    def test_manual_orders_are_not_changed_by_ai_paper_policy(self):
        account = SimpleNamespace(account_type="real")
        ExecutionEngine._assert_ai_execution_environment(account, "manual_command")
