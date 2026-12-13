"""Enforce broker onboarding only for trading-workspace browser routes.

Account management and operational observability remain available to a signed-in
AlgoBot user before Deriv is connected. Actual trading/API actions must still
enforce their own broker and risk permissions; browser middleware is not an API
authorization boundary.
"""
from django.shortcuts import redirect


class BrokerOnboardingMiddleware:
    """Require an eligible Deriv connection before entering trading pages."""

    EXEMPT_PREFIXES = (
        "/admin/", "/static/", "/media/", "/health/",
        "/login/", "/register/", "/logout/", "/accounts/login/",
        "/verify-email/", "/forgot-password/", "/reset-password/",
        "/account/identity/", "/account/google/unlink/", "/auth/google/",
        "/callback/", "/webhooks/", "/payments/",
        "/profile/complete/", "/profile/picture/",
        "/billing/", "/saas/", "/developer/", "/api/",
    )

    # These pages depend on a live broker connection to perform trading.
    # Settings/profile and monitoring pages remain usable during onboarding.
    PROTECTED_BROWSER_PREFIXES = (
        "/dashboard/", "/markets/", "/market-scanner/", "/strategies/",
        "/trading/", "/backtesting/", "/predictions/", "/model-lab/",
        "/performance/", "/orders/", "/positions/", "/signals/",
        "/portfolio/", "/risk/", "/trade-history/",
        "/analysis/", "/smart-money/",
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        path = request.path_info or "/"
        if path == "/" or any(path.startswith(prefix) for prefix in self.EXEMPT_PREFIXES):
            return self.get_response(request)
        # Research API routes under /analysis/ are authenticated data APIs, not
        # browser workspace entry points. They perform their own account-scoped
        # checks and must not be converted into email/broker onboarding redirects.
        if path.startswith("/analysis/") and path.rstrip("/").endswith(
            ("/data", "/markets", "/contracts", "/account-context", "/proposal")
        ):
            return self.get_response(request)
        user = getattr(request, "user", None)
        if not user or not user.is_authenticated:
            return self.get_response(request)

        # Verify email before profile completion on protected trading routes.
        # This preserves the account-verification sequence for legacy sessions
        # while still preventing incomplete profiles from reaching the funnel.
        from apps.core.broker_onboarding import has_authorized_broker_connection, has_verified_account_email
        protected_workspace = any(
            path.startswith(prefix) for prefix in self.PROTECTED_BROWSER_PREFIXES
        )
        if protected_workspace and not has_verified_account_email(user):
            return redirect("verify_email_page")

        # Enforce mandatory profile completion at the funnel destinations that
        # must never be skipped: dashboard and broker onboarding. Do not turn
        # this into a global account lock; settings, recovery, notifications,
        # and non-trading operational pages must remain reachable.
        profile_required_prefixes = (
            "/dashboard/",
            "/brokers/marketplace/",
            "/brokers/connect/",
        )
        if any(path.startswith(prefix) for prefix in profile_required_prefixes):
            from apps.core.profile_completion import profile_is_complete
            if not profile_is_complete(user):
                return redirect("profile_completion_page")
        if not protected_workspace:
            return self.get_response(request)
        if has_authorized_broker_connection(user, request=request):
            return self.get_response(request)

        requested = request.get_full_path()
        if requested.startswith("/") and not requested.startswith("//") and "\\\\" not in requested:
            request.session["broker_onboarding_next"] = requested
        return redirect("broker_marketplace_page")
