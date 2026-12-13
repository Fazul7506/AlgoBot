"""OAuth API endpoints backed exclusively by the canonical brokers.BrokerAccount model."""

import logging
from django.db import transaction
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework import status
from django.utils import timezone

from apps.brokers.models import BrokerAccount, BrokerConnection
from apps.core.account_context import SESSION_KEY, clear_selected_account
from apps.core.services.oauth_service import DerivOAuthService

logger = logging.getLogger("oauth")


def _account(request):
    """Resolve a Deriv account only from an explicit ID or this user's session selection.

    Refresh/disconnect must still find a degraded account, so this intentionally
    does not use get_active_account(), which filters for currently connected
    accounts and may fall back to an arbitrary default account.
    """
    supplied_id = (
        getattr(request, "data", {}).get("broker_account_id")
        or getattr(request, "query_params", {}).get("broker_account_id")
    )
    accounts = BrokerAccount.objects.filter(
        user_id=request.user.pk,
        broker__broker_type="deriv",
        status="active",
    ).select_related("broker")
    if supplied_id:
        supplied_text = str(supplied_id).strip()
        if supplied_text.isdigit():
            selected = accounts.filter(pk=int(supplied_text)).first()
            if selected:
                return selected
        return accounts.filter(account_id=supplied_text).first()
    session = getattr(request, "session", None)
    selected_id = session.get(SESSION_KEY) if session is not None else None
    if selected_id:
        try:
            return accounts.filter(pk=int(selected_id)).first()
        except (TypeError, ValueError):
            session.pop(SESSION_KEY, None)
            session.modified = True
            return None
    # One account is unambiguous; multiple accounts require an explicit choice.
    if accounts.count() == 1:
        return accounts.first()
    return None


def _persist_refreshed_credentials(account, token_data):
    """Persist rotated Deriv OAuth credentials consistently for this user's active accounts."""
    access_token = token_data.get('access_token') or ''
    if not access_token:
        raise ValueError('Refreshed access token is missing')
    refresh_token = token_data.get('refresh_token')
    expires_at = DerivOAuthService.parse_token_expiry(int(token_data.get('expires_in', 3600)))
    refreshed_at = timezone.now()
    with transaction.atomic():
        linked_accounts = BrokerAccount.objects.filter(
            user_id=account.user_id,
            broker_id=account.broker_id,
            status='active',
        ).select_for_update()
        for linked in linked_accounts:
            linked.set_access_token(access_token)
            if refresh_token:
                linked.set_refresh_token(refresh_token)
            linked.expires_at = expires_at
            linked.token_status = 'active'
            linked.last_refresh = refreshed_at
            linked.save(update_fields=['access_token', 'refresh_token', 'expires_at', 'token_status', 'last_refresh'])
    return expires_at


def _serialize(account):
    if not account: return None
    credentials = account.credentials or {}
    metadata = account.broker.metadata or {}
    account_type = str(credentials.get('account_type') or '').lower().strip()
    if account_type not in {'demo', 'real'}:
        account_type = 'unknown'
    return {'account_id':account.account_id,'account_type':account_type,'currency':account.currency,'token_status':account.token_status,'is_token_expired':account.is_token_expired,'expires_at':account.expires_at.isoformat() if account.expires_at else None,'last_refresh':account.last_refresh.isoformat() if account.last_refresh else None,'connected_at':account.created_at.isoformat(),'avatar_url':str(credentials.get('avatar_url') or metadata.get('avatar_url') or ''),'broker':account.broker.name}


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def disconnect_deriv(request):
    account=_account(request)
    if not account: return Response({'status':'success','message':'No Deriv account connected'},status=status.HTTP_200_OK)
    try:
        with transaction.atomic():
            account.token_status = 'revoked'
            account.status = 'disabled'
            # A local disconnect must also erase stored bearer credentials.
            # The provider token may expire later, but AlgoBot must no longer
            # retain or reuse it after the user disconnects this account.
            account.access_token = ''
            account.refresh_token = ''
            account.save(update_fields=['token_status', 'status', 'access_token', 'refresh_token'])
            # Keep the connection table consistent with the credential state;
            # a disabled account must not continue to display as live/connected.
            BrokerConnection.objects.filter(broker_account=account).update(
                status='disconnected', last_ping=None, updated_at=timezone.now()
            )
            if str(request.session.get('active_broker_account_id') or '') == str(account.pk):
                clear_selected_account(request)
        logger.info('deriv_oauth_disconnected',extra={'user_id':request.user.id,'account_id':account.account_id})
        return Response({'status':'success','message':'Deriv was disconnected from AlgoBot and locally stored credentials were erased. Provider-side authorization revocation must be completed in Deriv account settings because this integration does not currently use a documented provider revocation endpoint.'},status=status.HTTP_200_OK)
    except Exception as exc:
        logger.exception('deriv_oauth_disconnect_failed',extra={'error':str(exc)})
        return Response({'status':'error','message':'Failed to disconnect Deriv account'},status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def refresh_deriv_token(request):
    account=_account(request)
    if not account: return Response({'status':'error','message':'No Deriv account connected. Please reconnect your Deriv account.'},status=status.HTTP_404_NOT_FOUND)
    try:
        refresh_token=account.get_refresh_token()
    except Exception as exc:
        logger.warning('deriv_oauth_refresh_credentials_unreadable', extra={'user_id':request.user.pk,'broker_account_id':account.pk,'error_type':exc.__class__.__name__})
        return Response({'status':'error','message':'Stored broker credentials cannot be read securely. Reauthorize the broker connection.'},status=status.HTTP_409_CONFLICT)
    if not refresh_token: return Response({'status':'error','message':'No refresh token available. Please reconnect your Deriv account.'},status=status.HTTP_400_BAD_REQUEST)
    try:
        success,token_data,error=DerivOAuthService.refresh_access_token(refresh_token)
        if not success:
            account.token_status='expired'
            account.save(update_fields=['token_status'])
            BrokerConnection.objects.filter(broker_account=account).update(
                status='degraded', last_ping=None, updated_at=timezone.now()
            )
            return Response({'status':'error','message':'Token refresh failed; reconnect the broker account.'},status=status.HTTP_502_BAD_GATEWAY)
        valid,validation_error=DerivOAuthService.validate_token_response(token_data)
        if not valid:
            BrokerConnection.objects.filter(broker_account=account).update(
                status='degraded', last_ping=None, updated_at=timezone.now()
            )
            return Response({'status':'error','message':'The broker returned an invalid token response.'},status=status.HTTP_502_BAD_GATEWAY)
        expires_at = _persist_refreshed_credentials(account, token_data)
        account.refresh_from_db()
        # Token rotation is not itself proof of a healthy WebSocket session.
        BrokerConnection.objects.filter(broker_account=account).update(
            status='degraded', last_ping=None, updated_at=timezone.now()
        )
        return Response({'status':'success','message':'Token refreshed. Run account sync to verify the live broker connection.','connection_status':'degraded','expires_at':expires_at.isoformat() if expires_at else None},status=status.HTTP_200_OK)
    except Exception as exc:
        logger.exception('deriv_oauth_refresh_exception',extra={'error':str(exc)})
        return Response({'status':'error','message':'Failed to refresh token'},status=status.HTTP_500_INTERNAL_SERVER_ERROR)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def deriv_account_status(request):
    return Response({'status':'success','account':_serialize(_account(request))},status=status.HTTP_200_OK)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def reconnect_deriv(request):
    account=_account(request)
    if not account:
        return Response({'status':'success','message':'No Deriv account connected','requires_oauth':True,'oauth_url':'/brokers/connect/?broker=deriv'},status=status.HTTP_200_OK)
    if account.token_status=='active' and not account.is_token_expired and account.status=='active':
        return Response({'status':'success','message':'Account is already connected','requires_oauth':False},status=status.HTTP_200_OK)
    try:
        refresh_token=account.get_refresh_token()
        if refresh_token:
            success,token_data,error=DerivOAuthService.refresh_access_token(refresh_token)
            if success:
                valid,_=DerivOAuthService.validate_token_response(token_data)
                if valid:
                    _persist_refreshed_credentials(account, token_data)
                    account.refresh_from_db()
                    # Token rotation is not proof of a healthy WebSocket session.
                    BrokerConnection.objects.filter(broker_account=account).update(
                        status='degraded', last_ping=None, updated_at=timezone.now()
                    )
                    return Response({'status':'success','message':'Credentials refreshed; synchronize the account to verify its live connection.','connection_status':'degraded','requires_connection_check':True,'requires_oauth':False},status=status.HTTP_200_OK)
    except Exception as exc:
        logger.warning('deriv_oauth_reconnect_credentials_unavailable', extra={'user_id':request.user.pk,'broker_account_id':account.pk,'error_type':exc.__class__.__name__})
        return Response({'status':'error','message':'Stored broker credentials cannot be read or refreshed securely. Reauthorize the broker connection.','requires_oauth':True,'oauth_url':'/brokers/connect/?broker=deriv'},status=status.HTTP_409_CONFLICT)
    return Response({'status':'success','message':'Full re-authentication required','requires_oauth':True,'oauth_url':'/brokers/connect/?broker=deriv'},status=status.HTTP_200_OK)
