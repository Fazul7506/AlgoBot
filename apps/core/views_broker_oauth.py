"""Shared Deriv OAuth account helpers.

The browser callback lives exclusively in ``views_deriv_oauth_safe``. This
module contains only reusable account parsing, verification, and persistence
helpers so there is one canonical OAuth entry point and one canonical live-
connection path.
"""

import asyncio
import json

import requests
import websockets
from django.db import transaction
from django.conf import settings
from django.utils import timezone

from apps.brokers.models import BrokerAccount, BrokerConnection
from apps.brokers.services import BrokerConnectionService
from apps.core.services.oauth_service import DerivOAuthService


DERIV_ACCOUNTS_URL = settings.DERIV_OPTIONS_ACCOUNTS_URL


def _verify_authenticated_websocket(*args, **kwargs):
    """Compatibility hook for callers that optionally verify broker streams."""
    return None


def _account_records(payload: dict) -> list[dict]:
    data = payload.get("data", []) if isinstance(payload, dict) else []
    if isinstance(data, dict):
        data = [data]
    return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []


def _select_account(payload: dict) -> dict | None:
    accounts = _account_records(payload)
    return accounts[0] if accounts else None


def _account_id(record: dict) -> str:
    return str(record.get("account_id") or record.get("loginid") or "").strip()


def _account_type(record: dict, websocket_balance: dict | None = None) -> str:
    websocket_balance = websocket_balance or {}
    value = str(record.get("account_type") or "").lower().strip()
    if value not in {"real", "demo"}:
        value = ""
    is_virtual = record.get("is_virtual")
    if is_virtual is None:
        is_virtual = websocket_balance.get("is_virtual")
    if isinstance(is_virtual, int) and not isinstance(is_virtual, bool) and is_virtual in (0, 1):
        is_virtual = is_virtual == 1
    elif isinstance(is_virtual, str):
        normalized = is_virtual.strip().lower()
        if normalized in {"1", "true"}:
            is_virtual = True
        elif normalized in {"0", "false"}:
            is_virtual = False
        else:
            is_virtual = None
    if isinstance(is_virtual, bool):
        verified_type = "demo" if is_virtual else "real"
        if value and value != verified_type:
            return "unknown"
        return verified_type
    # Do not infer REAL when the provider has not supplied a verifiable
    # account type; an unknown environment must never pass account-switch gates.
    return value or "unknown"


def _verify_account(access_token: str) -> tuple[dict | None, list[dict]]:
    """Verify the OAuth credential and return the selected account plus all accounts."""
    headers = {"Authorization": f"Bearer {access_token}", "Deriv-App-ID": settings.DERIV_APP_ID, "Accept": "application/json"}
    try:
        response = requests.get(DERIV_ACCOUNTS_URL, headers=headers, timeout=(3.05, 10))
        response.raise_for_status()
        payload = response.json()
    except requests.HTTPError as exc:
        status = exc.response.status_code if exc.response is not None else None
        if status == 401:
            raise ValueError("Deriv rejected the OAuth access token") from exc
        if status == 403:
            raise ValueError("Deriv denied access to the trading account") from exc
        raise ValueError("Deriv account verification failed") from exc
    except (requests.RequestException, ValueError) as exc:
        raise ValueError("Deriv account verification is temporarily unavailable") from exc

    accounts = _account_records(payload)
    return _select_account(payload), accounts


async def _authorize_deriv_identity_async(access_token: str) -> dict:
    """Authorize a Deriv WebSocket and return the provider identity payload."""
    # Identity authorization is an authenticated control-plane operation.
    # DERIV_PUBLIC_WS_URL is explicitly the unauthenticated public market-data
    # endpoint; sending an OAuth authorize request there can be rejected by
    # Deriv and surfaces as the generic ValueError seen in production logs.
    endpoint = getattr(settings, "DERIV_AUTH_WS_BASE_URL", "").strip()
    if not endpoint:
        raise ValueError("DERIV_AUTH_WS_BASE_URL is not configured")
    async with websockets.connect(
        endpoint,
        open_timeout=10,
        close_timeout=5,
        ping_interval=None,
    ) as ws:
        await ws.send(json.dumps({"authorize": access_token, "req_id": 1}))
        response = json.loads(await asyncio.wait_for(ws.recv(), 10))
    if response.get("error"):
        error = response["error"]
        raise ValueError(str(error.get("message") or error.get("code") or "Deriv identity authorization failed"))
    identity = response.get("authorize") or response.get("data") or {}
    return identity if isinstance(identity, dict) else {}


def fetch_deriv_identity(access_token: str) -> dict:
    """Fetch non-secret identity attributes exposed by Deriv OAuth authorization."""
    return asyncio.run(_authorize_deriv_identity_async(access_token))


def _safe_deriv_identity(identity: dict | None) -> dict:
    """Persist only provider identity attributes; never store OAuth tokens here."""
    if not isinstance(identity, dict):
        return {}
    allowed = {
        "user_id", "loginid", "email", "fullname", "first_name", "last_name",
        "username", "country", "residence", "preferred_language", "language",
        "timezone", "phone", "phone_number", "country_code", "avatar_url",
    }
    return {
        key: value
        for key, value in identity.items()
        if key in allowed and value not in (None, "", [])
        and isinstance(value, (str, int, float, bool))
    }


def sync_deriv_user_identity(user, identity: dict | None, profile=None):
    """Project Deriv identity fields into AlgoBot's user/profile without replacing secrets."""
    safe = _safe_deriv_identity(identity)
    if not safe:
        return {}

    changed = []
    # A broker email is provider metadata, not authority to replace an
    # existing AlgoBot login/recovery address. Only seed a blank local email,
    # and only when no other local user already owns that address. Never mark
    # the address verified here; verification is a separate local workflow.
    email = str(safe.get("email") or "").strip().lower()
    if email and not str(getattr(user, "email", "") or "").strip():
        email_exists = user.__class__.objects.filter(email__iexact=email).exclude(pk=user.pk).exists()
        if not email_exists:
            user.email = email
            changed.append("email")

    first_name = str(safe.get("first_name") or "").strip()
    last_name = str(safe.get("last_name") or "").strip()
    fullname = str(safe.get("fullname") or "").strip()
    if fullname and (not first_name or not last_name):
        parts = fullname.split()
        first_name = first_name or parts[0]
        last_name = last_name or (" ".join(parts[1:]) if len(parts) > 1 else "")
    if first_name:
        user.first_name = first_name
        changed.append("first_name")
    if last_name:
        user.last_name = last_name
        changed.append("last_name")
    if changed:
        user.save(update_fields=sorted(set(changed)))

    if profile is not None:
        profile_changed = []
        country = str(safe.get("country") or safe.get("residence") or "").strip()
        avatar_url = str(safe.get("avatar_url") or "").strip()
        if country:
            profile.country = country
            profile_changed.append("country")
        if avatar_url:
            profile.avatar_url = avatar_url
            profile_changed.append("avatar_url")
        if profile_changed:
            profile.save(update_fields=sorted(set(profile_changed) | {"updated_at"}))

    return safe


@transaction.atomic
def _persist_deriv_account(*, user, broker, record, access_token, refresh_token, expires_at, websocket_balance=None, websocket_health="not_checked", deriv_identity=None):
    """Persist one Deriv account returned by OAuth without preferred-account state."""
    account_id = _account_id(record)
    if not account_id:
        return None
    websocket_balance = websocket_balance or {}
    currency = record.get("currency") or websocket_balance.get("currency")
    balance_value = record.get("balance")
    if balance_value is None:
        balance_value = websocket_balance.get("balance")
    equity_value = websocket_balance.get("equity")
    avatar_url = str(record.get("avatar_url") or websocket_balance.get("avatar_url") or "").strip()
    account_type = _account_type(record, websocket_balance)

    broker_account, _ = BrokerAccount.objects.get_or_create(broker=broker, account_id=account_id, defaults={"user": user})
    # Broker/account_id is globally unique. Never transfer an existing account
    # to whichever user happens to complete an OAuth callback; ownership must
    # be established before any credentials or account metadata are changed.
    if broker_account.user_id != user.pk:
        return None
    # OAuth account-list metadata is not a completed account-scoped snapshot.
    # Preserve existing financial fields when the provider omits them and keep
    # the snapshot freshness marker empty until SynchronizationService verifies
    # the exact account through its authenticated adapter.
    if currency:
        broker_account.currency = currency
    if balance_value is not None:
        broker_account.balance = balance_value
    if equity_value is not None:
        broker_account.equity = equity_value
    broker_account.status = "active"
    broker_account.credentials = {
        **(broker_account.credentials or {}),
        "account_type": account_type,
        "connection_health": "not_checked",
        "oauth_identity_health": websocket_health,
        **({"avatar_url": avatar_url} if avatar_url else {}),
        **({"deriv_identity": _safe_deriv_identity(deriv_identity)} if deriv_identity else {}),
    }
    broker_account.set_access_token(access_token)
    broker_account.set_refresh_token(refresh_token or "")
    broker_account.expires_at = expires_at
    broker_account.token_status = "active"
    broker_account.last_refresh = timezone.now()
    broker_account.last_synced_at = None
    broker_account.save()

    BrokerConnection.objects.update_or_create(
        broker_account=broker_account,
        defaults={
            "broker": broker,
            # The global OAuth authorize identity is not proof that this
            # selected account's OTP WebSocket and financial snapshot work.
            "status": "degraded",
            "last_ping": None,
            "connected_at": timezone.now(),
            "heartbeat": {
                "oauth_verified": True,
                "websocket_health": websocket_health,
                "connection_validation": "pending",
            },
        },
    )
    return broker_account
