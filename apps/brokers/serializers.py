from decimal import Decimal

from rest_framework import serializers
from .models import Broker, BrokerAccount, BrokerConnection, Order, ExecutionReport, Position, TradeReconciliation
from . import constants as broker_constants
from apps.core.account_context import get_active_account

class BrokerSerializer(serializers.ModelSerializer):
    supports_live = serializers.SerializerMethodField()
    live_capability_status = serializers.SerializerMethodField()

    class Meta:
        model = Broker
        fields = "__all__"

    def get_supports_live(self, obj):
        return bool(obj.is_live_trading_supported)

    def get_live_capability_status(self, obj):
        return obj.live_capability_status

class BrokerAccountSerializer(serializers.ModelSerializer):
    balance=serializers.SerializerMethodField(); currency=serializers.SerializerMethodField(); broker=serializers.SerializerMethodField(); broker_name=serializers.CharField(source='broker.name',read_only=True); broker_account_id=serializers.CharField(source='account_id',read_only=True); deriv_identity=serializers.SerializerMethodField(); account_type=serializers.SerializerMethodField(); avatar_url=serializers.SerializerMethodField(); display_name=serializers.SerializerMethodField(); branding=serializers.SerializerMethodField(); is_connected=serializers.SerializerMethodField(); credential_status=serializers.CharField(read_only=True); data_freshness=serializers.SerializerMethodField(); switch_enabled=serializers.SerializerMethodField(); selection_eligible=serializers.SerializerMethodField(); connection_eligible=serializers.SerializerMethodField(); snapshot_ready=serializers.SerializerMethodField(); equity=serializers.SerializerMethodField(); margin=serializers.SerializerMethodField(); free_margin=serializers.SerializerMethodField(); net_profit_loss=serializers.SerializerMethodField(); is_active=serializers.SerializerMethodField()
    class Meta:
        model=BrokerAccount
        fields=['id','user','broker','broker_name','broker_account_id','account_id','account_type','deriv_identity','avatar_url','display_name','branding','currency','balance','equity','margin','free_margin','net_profit_loss','status','is_active','is_connected','credential_status','last_synced_at','data_freshness','switch_enabled','selection_eligible','connection_eligible','snapshot_ready','created_at']
        read_only_fields=['user','balance','currency','equity','margin','free_margin','net_profit_loss','last_synced_at','broker_account_id','account_type','avatar_url','display_name','branding','is_active','is_connected','data_freshness','switch_enabled','selection_eligible','connection_eligible','snapshot_ready']
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        request = self.context.get('request')
        self._active_account_id = None
        if request and getattr(request, 'user', None) and request.user.is_authenticated:
            active = get_active_account(request.user, request=request)
            self._active_account_id = active.pk if active else None

    def _realtime(self,obj):
        value=(obj.credentials or {}).get('realtime') or {}; return value if isinstance(value,dict) else {}
    def _broker_metadata(self,obj):
        value=obj.broker.metadata or {}; return value if isinstance(value,dict) else {}
    def get_broker(self,obj):
        m=self._broker_metadata(obj); return {'id':obj.broker_id,'name':obj.broker.name,'type':obj.broker.broker_type,'status':obj.broker.status,'avatar_url':str(m.get('avatar_url') or '')}
    def get_deriv_identity(self,obj):
        if obj.broker.broker_type != 'deriv':
            return {}
        value = (obj.credentials or {}).get('deriv_identity') or {}
        return value if isinstance(value, dict) else {}

    def _has_snapshot_field(self, obj, field):
        if not obj.last_synced_at:
            return False
        credentials = obj.credentials if isinstance(obj.credentials, dict) else {}
        supplied = credentials.get('financial_snapshot_fields')
        return isinstance(supplied, list) and field in supplied

    def _snapshot_decimal(self, obj, field):
        if not self._has_snapshot_field(obj, field):
            return None
        value = getattr(obj, field, None)
        if value is None:
            return None
        return format(Decimal(str(value)), '.8f')

    def get_balance(self,obj):
        # Never expose a model default as a broker-reported financial value.
        return self._snapshot_decimal(obj, 'balance')

    def get_currency(self,obj):
        return obj.currency if self._has_snapshot_field(obj, 'currency') and obj.currency else None

    def get_account_type(self,obj):
        value = obj.account_type
        return value if value in {'real', 'demo'} else 'unknown'
    def get_avatar_url(self,obj):
        r,m=self._realtime(obj),self._broker_metadata(obj); return str(r.get('avatar_url') or m.get('avatar_url') or '')
    def get_display_name(self,obj): return f'{obj.broker.name} · {obj.account_id}'
    def get_branding(self,obj):
        r,m=self._realtime(obj),self._broker_metadata(obj); t=self.get_account_type(obj); p=str(m.get('provider') or obj.broker.name); a=str(r.get('avatar_url') or m.get('avatar_url') or '')
        identity=self.get_deriv_identity(obj) if obj.broker.broker_type == 'deriv' else {}
        raw_country=r.get('country_code') or r.get('country') or identity.get('country_code') or identity.get('country') or m.get('country_code') or ''
        if isinstance(raw_country,dict): raw_country=raw_country.get('code') or raw_country.get('country_code') or ''
        country=str(raw_country).strip().upper()
        country={'USA':'US','UNITED STATES':'US','UNITED STATES OF AMERICA':'US','UK':'GB','UNITED KINGDOM':'GB'}.get(country,country)
        if len(country)!=2 or not country.isalpha(): country=''
        country_name=str(r.get('country_name') or identity.get('country_name') or m.get('country_name') or '')
        flag=str(r.get('flag') or identity.get('flag') or m.get('flag') or '')
        if not flag and country: flag='https://flagcdn.com/'+country.lower()+'.svg'
        return {'provider':p,'powered_by':p,'country_code':country,'country_name':country_name,'flag':flag,'avatar_url':a,'account_type':t,'label':f'{p} Demo Account' if t=='demo' else f'{p} Real Account' if t=='real' else f'{p} Account'}
    def get_is_active(self,obj): return self._active_account_id == obj.pk
    def get_is_connected(self,obj):
        prefetched = getattr(obj, '_connected_connections', None)
        if prefetched is not None:
            return bool(prefetched)
        return obj.connections.filter(status='connected').exists()
    def get_data_freshness(self,obj):
        if not obj.last_synced_at:return {'state':'never_synced','seconds':None}
        from django.utils import timezone
        s=max(0,int((timezone.now()-obj.last_synced_at).total_seconds())); return {'state':'fresh' if s<=60 else 'stale','seconds':s}
    def get_switch_enabled(self,obj): return bool(obj.is_selection_eligible)
    def get_selection_eligible(self,obj): return bool(obj.is_selection_eligible)
    def get_connection_eligible(self,obj): return bool(obj.is_connection_eligible)
    def get_snapshot_ready(self,obj): return bool(obj.last_synced_at)
    def get_equity(self,obj):
        if not self._has_snapshot_field(obj, 'equity'):return None
        r=self._realtime(obj); value=r.get('equity') if r.get('equity') is not None else obj.equity
        return format(Decimal(str(value)), '.8f') if value is not None else None
    def get_margin(self,obj):
        if not self._has_snapshot_field(obj, 'margin'):return None
        r=self._realtime(obj); value=r.get('margin') if r.get('margin') is not None else obj.margin
        return format(Decimal(str(value)), '.8f') if value is not None else None
    def get_free_margin(self,obj):
        if not self._has_snapshot_field(obj, 'free_margin'):return None
        r=self._realtime(obj); value=r.get('available_margin') if r.get('available_margin') is not None else obj.free_margin
        return format(Decimal(str(value)), '.8f') if value is not None else None
    def get_net_profit_loss(self,obj): return self._realtime(obj).get('unrealized_pnl')

class BrokerConnectionSerializer(serializers.ModelSerializer):
    class Meta: model=BrokerConnection; fields='__all__'
class OrderSerializer(serializers.ModelSerializer):
    contract_type = serializers.CharField(required=False, allow_blank=True, max_length=40)

    class Meta:
        model = Order
        fields = [
            'id', 'user', 'broker', 'account', 'strategy', 'symbol', 'direction',
            'order_type', 'contract_type', 'stake', 'quantity', 'price', 'status',
            'client_order_id', 'broker_order_id', 'routing_context',
            'submitted_at', 'executed_at', 'created_at', 'updated_at'
        ]
        read_only_fields = [
            'id', 'user', 'broker', 'status', 'broker_order_id',
            'routing_context', 'submitted_at', 'executed_at', 'created_at', 'updated_at'
        ]

    def validate(self, attrs):
        attrs = super().validate(attrs)
        account = attrs.get('account')
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if account is None:
            return attrs
        if not user or not user.is_authenticated or account.user_id != user.id:
            raise serializers.ValidationError({
                'account': 'The selected broker account does not belong to the authenticated user.'
            })
        if account.status != 'active' or account.broker.status != 'active':
            raise serializers.ValidationError({'account': 'The selected broker account is not active.'})
        return attrs

    def validate_direction(self, value):
        value = str(value).strip().lower()
        allowed = set(broker_constants.DIRECTIONS)
        if value not in allowed:
            raise serializers.ValidationError(f'Unsupported order direction: {value}')
        return value

    def validate_order_type(self, value):
        value = str(value).strip().lower()
        allowed = set(broker_constants.ORDER_TYPES)
        if value not in allowed:
            raise serializers.ValidationError(f'Unsupported order type: {value}')
        return value

class ExecutionReportSerializer(serializers.ModelSerializer):
    symbol=serializers.CharField(source='order.symbol',read_only=True); direction=serializers.CharField(source='order.direction',read_only=True); broker_order_id=serializers.CharField(source='order.broker_order_id',read_only=True)
    class Meta: model=ExecutionReport; fields=['id','order','execution_price','requested_price','slippage','latency','fees','status','raw_report','created_at','symbol','direction','broker_order_id']
class PositionSerializer(serializers.ModelSerializer):
    class Meta: model=Position; fields='__all__'
class TradeReconciliationSerializer(serializers.ModelSerializer):
    class Meta: model=TradeReconciliation; fields='__all__'
