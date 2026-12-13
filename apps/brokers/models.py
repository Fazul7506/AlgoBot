from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.services.encryption_service import CredentialEncryptionService
from . import constants as c

choices = lambda xs: [(x, x.replace('_', ' ').title()) for x in xs]

class Broker(models.Model):
    name = models.CharField(max_length=120, unique=True)
    broker_type = models.CharField(max_length=40, choices=choices(c.BROKER_TYPES), db_index=True)
    status = models.CharField(max_length=24, choices=choices(c.BROKER_STATUSES), default='active', db_index=True)
    version = models.CharField(max_length=40, blank=True)
    api_endpoint = models.URLField(blank=True)
    websocket_endpoint = models.URLField(blank=True)
    supports_demo = models.BooleanField(default=True)
    supports_live = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta: ordering=['name']
    def __str__(self): return f'{self.name} ({self.broker_type})'
    @property
    def is_live_trading_supported(self):
        """Expose live readiness only for an explicitly production-supported adapter."""
        from .constants import PRODUCTION_BROKERS
        metadata = self.metadata if isinstance(self.metadata, dict) else {}
        adapter_state = str(metadata.get("adapter_state") or "").lower()
        return bool(
            self.supports_live
            and self.status == "active"
            and self.broker_type in PRODUCTION_BROKERS
            and adapter_state in {"", "production"}
        )

    @property
    def live_capability_status(self):
        from .constants import PRODUCTION_BROKERS
        if self.is_live_trading_supported:
            return "production_supported"
        if self.broker_type not in PRODUCTION_BROKERS:
            return "setup_required"
        return "disabled"

class BrokerAccount(models.Model):
    TOKEN_STATUS_CHOICES=[('active','Active'),('expired','Expired'),('revoked','Revoked'),('refreshing','Refreshing')]
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name='multi_broker_accounts'); broker=models.ForeignKey(Broker,on_delete=models.CASCADE,related_name='broker_accounts'); account_id=models.CharField(max_length=120); currency=models.CharField(max_length=12,blank=True,default=''); balance=models.DecimalField(max_digits=20,decimal_places=8,default=0); equity=models.DecimalField(max_digits=20,decimal_places=8,default=0); margin=models.DecimalField(max_digits=20,decimal_places=8,default=0); free_margin=models.DecimalField(max_digits=20,decimal_places=8,default=0); status=models.CharField(max_length=24,choices=choices(c.ACCOUNT_STATUSES),default='active'); credentials=models.JSONField(default=dict,blank=True); access_token=models.TextField(blank=True); refresh_token=models.TextField(blank=True); token_status=models.CharField(max_length=20,choices=TOKEN_STATUS_CHOICES,default='active',db_index=True); expires_at=models.DateTimeField(null=True,blank=True,db_index=True); last_refresh=models.DateTimeField(null=True,blank=True); last_synced_at=models.DateTimeField(null=True,blank=True); created_at=models.DateTimeField(auto_now_add=True)
    class Meta:
        unique_together=[('broker','account_id')]
        indexes=[models.Index(fields=['user','status']),models.Index(fields=['user','token_status'])]
    def __str__(self): return f'{self.broker.broker_type}:{self.account_id}'
    def set_access_token(self,token): self.access_token=CredentialEncryptionService().encrypt(token or '')
    def get_access_token(self): return CredentialEncryptionService().decrypt(self.access_token) or '' if self.access_token else ''
    def set_refresh_token(self,token): self.refresh_token=CredentialEncryptionService().encrypt(token or '')
    def get_refresh_token(self): return CredentialEncryptionService().decrypt(self.refresh_token) or '' if self.refresh_token else ''
    @property
    def is_token_expired(self): return bool(self.expires_at and self.expires_at<=timezone.now())
    @property
    def credential_status(self):
        auth_type=str((self.broker.metadata or {}).get('auth') or '').lower(); requires_oauth=self.broker.broker_type=='deriv' or auth_type=='oauth'
        if not requires_oauth:return 'ready'
        if self.token_status!='active' or self.is_token_expired:return 'credentials_expired'
        try:
            access_token=self.get_access_token()
        except Exception:
            # Missing keys, key mismatches, and legacy unencrypted fields must
            # never be treated as a usable broker credential.
            return 'credentials_unavailable'
        if not access_token or access_token==self.access_token:return 'credentials_unavailable'
        return 'ready'
    @property
    def account_type(self):
        credentials=self.credentials or {}; value=credentials.get('account_type')
        if not value and isinstance(credentials.get('realtime'),dict): value=credentials['realtime'].get('account_type')
        value=str(value or '').lower().strip(); return value if value in {'demo','real'} else ''
    @property
    def is_connected(self): return self.connections.filter(status='connected').exists()
    @property
    def is_selection_eligible(self):
        """A credential-ready active account may be selected and connected.

        Connection establishment is part of the server-side selection workflow,
        so an existing BrokerConnection row is not required at this stage.
        """
        return (self.status == 'active' and self.broker.status == 'active' and self.credential_status == 'ready' and (self.broker.broker_type != 'deriv' or self.account_type in {'demo', 'real'}))
    @property
    def is_connection_eligible(self): return self.is_selection_eligible and self.is_connected

class BrokerConnection(models.Model):
    broker=models.ForeignKey(Broker,on_delete=models.CASCADE,related_name='connections'); broker_account=models.ForeignKey(BrokerAccount,on_delete=models.CASCADE,related_name='connections',null=True,blank=True); status=models.CharField(max_length=24,choices=choices(c.CONNECTION_STATUSES),default='disconnected'); latency=models.FloatField(default=0); last_ping=models.DateTimeField(null=True,blank=True); heartbeat=models.JSONField(default=dict,blank=True); connected_at=models.DateTimeField(null=True,blank=True); updated_at=models.DateTimeField(auto_now=True)
    class Meta:
        indexes=[models.Index(fields=['broker','status'],name='brokers_bro_broker__2b0b4d_idx'),models.Index(fields=['broker_account','status'],name='brokers_bro_acct_stat_idx'),models.Index(fields=['last_ping'],name='brokers_bro_last_pi_743fac_idx')]
        constraints=[models.UniqueConstraint(fields=['broker_account'],condition=Q(broker_account__isnull=False),name='unique_broker_connection_per_account')]

class BrokerConnectionLog(models.Model):
    broker_account=models.ForeignKey(BrokerAccount,on_delete=models.CASCADE,related_name='connection_logs'); status=models.CharField(max_length=50); latency=models.FloatField(null=True,blank=True); event=models.CharField(max_length=120); created_at=models.DateTimeField(auto_now_add=True)
    class Meta: ordering=['-created_at']; indexes=[models.Index(fields=['broker_account','-created_at']),models.Index(fields=['event'])]

class BrokerPermission(models.Model):
    broker=models.ForeignKey(Broker,on_delete=models.CASCADE,related_name='permissions'); permission=models.CharField(max_length=80); enabled=models.BooleanField(default=True)
    class Meta: unique_together=[('broker','permission')]

class Order(models.Model):
    user=models.ForeignKey(settings.AUTH_USER_MODEL,on_delete=models.CASCADE,related_name='broker_orders'); broker=models.ForeignKey(Broker,on_delete=models.PROTECT,related_name='orders'); account=models.ForeignKey(BrokerAccount,on_delete=models.PROTECT,related_name='orders'); strategy=models.CharField(max_length=120,blank=True); symbol=models.CharField(max_length=40,db_index=True); direction=models.CharField(max_length=16,choices=choices(c.DIRECTIONS)); order_type=models.CharField(max_length=32,choices=choices(c.ORDER_TYPES),default='market'); contract_type=models.CharField(max_length=40,choices=choices(c.CONTRACT_TYPES),blank=True); stake=models.DecimalField(max_digits=20,decimal_places=8,default=0); quantity=models.DecimalField(max_digits=20,decimal_places=8,default=0); price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True); status=models.CharField(max_length=32,choices=choices(c.ORDER_STATUSES),default='created',db_index=True); client_order_id=models.CharField(max_length=100,blank=True,db_index=True); broker_order_id=models.CharField(max_length=120,blank=True,db_index=True); routing_context=models.JSONField(default=dict,blank=True); submitted_at=models.DateTimeField(null=True,blank=True); executed_at=models.DateTimeField(null=True,blank=True); created_at=models.DateTimeField(auto_now_add=True); updated_at=models.DateTimeField(auto_now=True)
    class Meta:
        ordering=['-created_at']; indexes=[models.Index(fields=['user','status']),models.Index(fields=['broker','status'],name='brokers_ord_broker__e4e374_idx'),models.Index(fields=['account','status'],name='brokers_ord_acct_stat_idx')]; constraints=[models.UniqueConstraint(fields=['user','account','client_order_id'],condition=~Q(client_order_id=''),name='unique_client_order_id_per_account')]

class ExecutionReport(models.Model):
    order=models.ForeignKey(Order,on_delete=models.CASCADE,related_name='execution_reports'); execution_price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True); requested_price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True); slippage=models.DecimalField(max_digits=20,decimal_places=8,default=0); latency=models.FloatField(default=0); fees=models.DecimalField(max_digits=20,decimal_places=8,default=0); status=models.CharField(max_length=32,choices=choices(c.ORDER_STATUSES),default='submitted'); raw_report=models.JSONField(default=dict,blank=True); created_at=models.DateTimeField(auto_now_add=True)

class Position(models.Model):
    """Canonical broker-authoritative position snapshot."""
    broker=models.ForeignKey(Broker,on_delete=models.PROTECT,related_name='positions')
    account=models.ForeignKey(BrokerAccount,on_delete=models.PROTECT,related_name='positions')
    contract_id=models.CharField(max_length=160,blank=True,db_index=True)
    transaction_id=models.CharField(max_length=160,blank=True,db_index=True)
    broker_order_id=models.CharField(max_length=160,blank=True,db_index=True)
    symbol=models.CharField(max_length=80,blank=True,db_index=True)
    display_name=models.CharField(max_length=160,blank=True)
    contract_type=models.CharField(max_length=80,blank=True)
    direction=models.CharField(max_length=32,blank=True)
    size=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    stake=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    entry_price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    current_price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    exit_price=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    payout=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    profit=models.DecimalField(max_digits=20,decimal_places=8,null=True,blank=True)
    currency=models.CharField(max_length=12,blank=True)
    status=models.CharField(max_length=40,default='unknown',db_index=True)
    opened_at=models.DateTimeField(null=True,blank=True)
    expiry_time=models.DateTimeField(null=True,blank=True)
    closed_at=models.DateTimeField(null=True,blank=True)
    settlement_time=models.DateTimeField(null=True,blank=True)
    broker_timestamp=models.DateTimeField(null=True,blank=True,db_index=True)
    last_synced_at=models.DateTimeField(null=True,blank=True,db_index=True)
    raw_data=models.JSONField(default=dict,blank=True)
    class Meta:
        ordering=['-broker_timestamp','-id']
        indexes=[
            models.Index(fields=['account','status','-broker_timestamp'],name='bro_pos_acct_status_time_idx'),
            models.Index(fields=['account','symbol','status'],name='bro_pos_acct_symbol_status_idx'),
        ]
        constraints=[
            models.UniqueConstraint(fields=['account','contract_id'],condition=~Q(contract_id=''),name='unique_broker_position_contract'),
        ]

class TradeReconciliation(models.Model):
    broker=models.ForeignKey(Broker,on_delete=models.CASCADE,related_name='reconciliations'); trade=models.JSONField(default=dict,blank=True); matched=models.BooleanField(default=False); difference=models.JSONField(default=dict,blank=True); repaired=models.BooleanField(default=False); timestamp=models.DateTimeField(auto_now_add=True)


class BrokerIntegrationRequest(models.Model):
    STATUS_CHOICES = [
        ("pending", "Pending"), ("in_progress", "In Progress"),
        ("completed", "Completed"), ("rejected", "Rejected"),
    ]
    provider_name = models.CharField(max_length=120, db_index=True)
    provider_website = models.URLField(blank=True)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="broker_integration_requests")
    contact_email = models.EmailField(blank=True)
    use_case = models.TextField()
    desired_capabilities = models.JSONField(default=list, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="pending", db_index=True)
    linked_pr_url = models.URLField(blank=True)
    team_notes = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.provider_name} integration request ({self.status})"


class BrokerIntegrationRun(models.Model):
    STATUS_CHOICES = [
        ("queued", "Queued"), ("generating", "Generating"),
        ("pr_open", "PR Open"), ("validating", "Validating"),
        ("failed", "Failed"), ("merged", "Merged"),
    ]
    provider_name = models.CharField(max_length=120, db_index=True)
    provider_slug = models.SlugField(max_length=120, db_index=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="queued", db_index=True)
    pull_request_number = models.PositiveIntegerField(null=True, blank=True)
    pull_request_url = models.URLField(blank=True)
    head_sha = models.CharField(max_length=64, blank=True)
    validation_results = models.JSONField(default=dict, blank=True)
    requested_enhancements = models.JSONField(default=list, blank=True)
    failure_detail = models.TextField(blank=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="broker_integration_runs")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"{self.provider_name} integration run ({self.status})"
