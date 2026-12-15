""""Authoritative authenticated-user broker account context.

The server-side session is the only active-account authority for browser/API
requests. Client storage and account-list order are never interpreted as an
active selection. A missing selection is restored only when exactly one
provider-connected account has a persisted authoritative snapshot; otherwise
the authenticated account-select action remains required.
"""
from rest_framework.authentication import SessionAuthentication

from apps.brokers.models import BrokerAccount

SESSION_KEY = "active_broker_account_id"

def connected_accounts(user):
    return (
        BrokerAccount.objects.filter(
            user=user,
            status="active",
            broker__status="active",
            connections__status="connected",
        )
        .select_related("broker")
        .distinct()
    )


def _session(request):
    """Return a session mapping when session middleware is installed."""
    return getattr(request, "session", None) if request is not None else None


def _has_known_environment(account):
    """Require explicit DEMO/REAL metadata for Deriv execution context."""
    return account.broker.broker_type != "deriv" or account.account_type in {"demo", "real"}


def _resolve_active_account(user, session=None, broker_type=None):
    # Selection identity and live connection health are separate state.
    # Preserve the explicitly selected account while its connection is
    # degraded so the workspace can show the correct Deriv account and offer
    # recovery. Execution and live-data paths still require
    # is_connection_eligible and a fresh authoritative snapshot.
    selected_id = session.get(SESSION_KEY) if session is not None else None
    if not selected_id:
        # Recover a lost browser selection only when there is exactly one
        # provider-connected account with a persisted authoritative snapshot.
        # Multiple connected accounts (for example Deriv DEMO and REAL) remain
        # an explicit user choice; never pick by list order or preference.
        if session is None:
            return None
        candidates = BrokerAccount.objects.filter(
            user=user,
            status="active",
            broker__status="active",
            connections__status="connected",
            last_synced_at__isnull=False,
        ).select_related("broker").distinct()
        verified_candidates = list(candidates.order_by("id")[:2])
        if len(verified_candidates) != 1:
            return None
        candidate = verified_candidates[0]
        if broker_type and candidate.broker.broker_type != broker_type:
            return None
        if not candidate.is_connection_eligible or not _has_known_environment(candidate):
            return None
        session[SESSION_KEY] = candidate.pk
        if hasattr(session, "modified"):
            session.modified = True
        return candidate

    qs = BrokerAccount.objects.filter(
        user=user,
        status="active",
        broker__status="active",
    ).select_related("broker")
    if broker_type:
        qs = qs.filter(broker__broker_type=broker_type)

    selected = qs.filter(pk=selected_id).first()
    if selected:
        return selected

    # A deleted, disabled, or deactivated account must fail closed. Never
    # silently fall back to another account.
    session.pop(SESSION_KEY, None)
    if hasattr(session, "modified"):
        session.modified = True
    return None


def browser_session_identity_conflicts(request, user):
    """Return True when a present Django session belongs to another user."""
    session = _session(request)
    if session is None:
        return False
    session_user_id = session.get("_auth_user_id")
    return bool(session_user_id and str(session_user_id) != str(getattr(user, "pk", "")))


def browser_session_matches_user(request, user):
    """Whether this request may read or mutate this user's browser session.

    JWT authentication can identify a different principal from the Django
    session cookie. Never let a JWT-backed API request clear or overwrite the
    browser session's active-account selection in that case.
    """
    session = _session(request)
    if session is None:
        return False
    session_user_id = session.get("_auth_user_id")
    if session_user_id is not None:
        return str(session_user_id) == str(getattr(user, "pk", ""))
    authenticator = getattr(request, "successful_authenticator", None)
    # DRF force_authenticate is a test-only authenticator used by APIClient and
    # APIRequestFactory. It deliberately bypasses the real authentication stack;
    # allow it to exercise the same session-backed account context as a browser.
    # Production JWT authenticators remain excluded unless the session principal
    # explicitly matches the JWT principal above.
    return (
        authenticator is None
        or isinstance(authenticator, SessionAuthentication)
        or (
            authenticator.__class__.__module__ == "rest_framework.request"
            and authenticator.__class__.__name__ == "ForcedAuthentication"
        )
    )


def get_active_account(user, request=None, broker_type=None):
    """Resolve the selected account from the matching server-side session.

    The selected account may be temporarily disconnected; callers that need
    live quotes or execution must separately enforce connection eligibility.
    """
    if request is not None and not browser_session_matches_user(request, user):
        return None
    return _resolve_active_account(user, _session(request), broker_type)


def get_active_account_for_session(user, session=None, broker_type=None):
    """Resolve the active account from an explicit Django session mapping.

    Channels consumers use this entry point so their account context follows
    the same authenticated session authority as HTTP views.
    """
    return _resolve_active_account(user, session, broker_type)


def require_active_account(user, request):
    account = get_active_account(user, request=request)
    if not account:
        raise ValueError("No connected broker account is available for this request.")
    if not account.is_connection_eligible or not account.last_synced_at:
        raise ValueError("The broker account connection or authoritative snapshot is not ready.")
    if not _has_known_environment(account):
        raise ValueError("The broker account environment is unknown; trading is blocked until DEMO/REAL is verified.")
    return account


def select_account(request, account):
    if not account or account.user_id != request.user.id:
        raise ValueError("Account does not belong to the authenticated user.")
    if not account.is_connection_eligible or not account.last_synced_at or not _has_known_environment(account):
        raise ValueError("The selected broker account is not connected, synchronized, ready, or has an unknown environment.")
    session = _session(request)
    if session is None or not browser_session_matches_user(request, request.user):
        raise ValueError("Account selection requires a browser session authenticated as the same user.")
    session[SESSION_KEY] = account.pk
    session.modified = True
    return account


def clear_selected_account(request):
    session = _session(request)
    if session is None:
        return
    session.pop(SESSION_KEY, None)
    session.modified = True
