"""Core models for user profiles, subscriptions, and bot settings."""
from django.db import models
from django.db.models import Q
from django.contrib.auth.models import User
from django.utils import timezone
import uuid


class UserProfile(models.Model):
    """Extended user profile with trading-specific settings"""
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='trading_profile')
    bio = models.TextField(blank=True)
    phone = models.CharField(max_length=32, blank=True)
    country = models.CharField(max_length=100, blank=True)
    date_of_birth = models.DateField(null=True, blank=True)
    gender = models.CharField(max_length=32, blank=True)
    timezone = models.CharField(max_length=100, default='UTC')
    # Non-secret, account-wide UI preferences; kept in the relational source of truth.
    account_preferences = models.JSONField(default=dict, blank=True)
    email_verified = models.BooleanField(default=False)
    email_verification_token = models.CharField(max_length=255, blank=True)
    email_verification_token_created_at = models.DateTimeField(null=True, blank=True)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    two_factor_enabled = models.BooleanField(default=False)
    two_factor_secret_encrypted = models.CharField(max_length=512, blank=True)
    two_factor_pending_secret_encrypted = models.CharField(max_length=512, blank=True)
    two_factor_recovery_codes = models.JSONField(default=list, blank=True)
    notifications_enabled = models.BooleanField(default=True)
    email_notifications_enabled = models.BooleanField(default=True)
    telegram_notifications_enabled = models.BooleanField(default=False)
    telegram_chat_id = models.CharField(max_length=50, blank=True)
    telegram_username = models.CharField(max_length=100, blank=True)
    telegram_connected_at = models.DateTimeField(null=True, blank=True)
    brevo_api_key = models.CharField(max_length=255, blank=True)
    brevo_sender_email = models.EmailField(blank=True)
    referral_code = models.CharField(max_length=32, blank=True, unique=True, null=True)
    referred_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True, related_name='referrals')
    referral_credits = models.DecimalField(max_digits=20, decimal_places=8, default=0)
    avatar_url = models.URLField(blank=True)  # Legacy external avatar, retained for backwards compatibility.
    profile_picture_data = models.BinaryField(blank=True, default=bytes)
    profile_picture_content_type = models.CharField(max_length=32, blank=True)
    terms_accepted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    last_login_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} Profile"


class Subscription(models.Model):
    """Subscription plans for monetization"""
    PLAN_CHOICES = [
        ('FREE', 'Free'),
        ('BASIC', 'Basic'),
        ('PRO', 'Professional'),
        ('ENTERPRISE', 'Enterprise'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='subscription')
    plan = models.CharField(max_length=20, choices=PLAN_CHOICES, default='FREE')
    max_strategies = models.IntegerField(default=1)
    max_concurrent_trades = models.IntegerField(default=5)
    api_calls_per_day = models.IntegerField(default=1000)
    price_cents = models.IntegerField(default=0)
    currency = models.CharField(max_length=10, default='USD')
    recurring = models.BooleanField(default=False)
    provider = models.CharField(max_length=32, blank=True)
    provider_subscription_id = models.CharField(max_length=255, blank=True)
    cancelled_at = models.DateTimeField(null=True, blank=True)
    cancellation_reason = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    renewed_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.CheckConstraint(condition=Q(price_cents__gte=0), name='core_subscription_price_nonnegative')]

    def __str__(self):
        return f"{self.user.username} - {self.plan}"


class PasswordResetToken(models.Model):
    """Secure password reset tokens"""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='reset_tokens')
    token = models.CharField(max_length=255, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def is_valid(self):
        return not self.used and timezone.now() < self.expires_at

    def __str__(self):
        return f"Reset token for {self.user.username}"


class BotSettings(models.Model):
    """Per-user bot configuration and settings"""
    STATUS_CHOICES = [
        ('IDLE', 'Idle'),
        ('RUNNING', 'Running'),
        ('PAUSED', 'Paused'),
        ('ERROR', 'Error'),
    ]
    user = models.OneToOneField(User, on_delete=models.CASCADE, related_name='bot_settings')
    is_enabled = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='IDLE')
    default_strategy = models.CharField(max_length=100, default='trend')
    max_daily_loss_pct = models.FloatField(default=0.05)
    risk_per_trade_pct = models.FloatField(default=0.01)
    max_concurrent_trades = models.IntegerField(default=5)
    min_win_rate = models.FloatField(default=0.50)
    email_notifications_enabled = models.BooleanField(default=True)
    telegram_notifications_enabled = models.BooleanField(default=False)
    telegram_chat_id = models.CharField(max_length=50, blank=True)
    telegram_username = models.CharField(max_length=100, blank=True)
    brevo_api_key = models.CharField(max_length=255, blank=True)
    brevo_sender_email = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f"{self.user.username} Bot Settings"



class Invoice(models.Model):
    """Invoice records with provider/checkout metadata."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='invoices')
    external_id = models.CharField(max_length=255, unique=True, db_index=True, null=True, blank=True)
    amount_cents = models.IntegerField()
    currency = models.CharField(max_length=10, default='USD')
    paid = models.BooleanField(default=False)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'])]
        constraints = [models.CheckConstraint(condition=Q(amount_cents__gte=0), name='core_invoice_amount_nonnegative')]

    def __str__(self):
        return f"Invoice {self.external_id or self.pk} - {self.currency.upper()} {self.amount_cents / 100:.2f}"


class Payment(models.Model):
    """Payment records linked to their invoice."""
    STATUS_CHOICES = [
        ('PENDING', 'Pending'),
        ('PROCESSING', 'Processing'),
        ('COMPLETED', 'Completed'),
        ('FAILED', 'Failed'),
        ('CANCELLED', 'Cancelled'),
        ('REFUNDED', 'Refunded'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='payments')
    invoice = models.ForeignKey(Invoice, on_delete=models.SET_NULL, null=True, blank=True, related_name='payments')
    external_id = models.CharField(max_length=255, unique=True, db_index=True, null=True, blank=True)
    amount_cents = models.IntegerField()
    currency = models.CharField(max_length=10, default='USD')
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default='PENDING', db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        indexes = [models.Index(fields=['user', '-created_at'])]
        constraints = [models.CheckConstraint(condition=Q(amount_cents__gte=0), name='core_payment_amount_nonnegative')]

    def __str__(self):
        return f"Payment {self.external_id or self.pk} - {self.status}"


class ReferralReward(models.Model):
    """Referral reward records"""
    referrer = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referral_rewards_given')
    referee = models.ForeignKey(User, on_delete=models.CASCADE, related_name='referral_rewards_received')
    amount_credits = models.DecimalField(max_digits=20, decimal_places=8)
    awarded_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-awarded_at']
        unique_together = ('referrer', 'referee')

    def __str__(self):
        return f"{self.referrer.username} -> {self.referee.username}: {self.amount_credits}"


class EncryptedCredential(models.Model):
    """Store encrypted credentials for external services"""
    CREDENTIAL_TYPES = [
        ('API_KEY', 'API Key'),
        ('OAUTH', 'OAuth Token'),
        ('USERNAME_PASSWORD', 'Username/Password'),
        ('CERTIFICATE', 'Certificate'),
    ]
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name='encrypted_credentials')
    service_name = models.CharField(max_length=100, db_index=True)
    credential_type = models.CharField(max_length=50, choices=CREDENTIAL_TYPES)
    encrypted_value = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']
        unique_together = ('user', 'service_name')
        indexes = [models.Index(fields=['user', 'service_name'])]

    def __str__(self):
        return f"{self.user.username} - {self.service_name}"


class PaymentWebhookEvent(models.Model):
    """Durable provider webhook receipt for deduplication, replay, and audit."""
    provider = models.CharField(max_length=32)
    event_key = models.CharField(max_length=255)
    payload_hash = models.CharField(max_length=64)
    external_id = models.CharField(max_length=255, blank=True)
    received_status = models.CharField(max_length=32, blank=True)
    processed_status = models.CharField(max_length=32, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    received_at = models.DateTimeField(auto_now_add=True, db_index=True)
    processed_at = models.DateTimeField(null=True, blank=True)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.CharField(max_length=500, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['provider', 'event_key'], name='core_webhook_provider_event_uniq')]
        indexes = [models.Index(fields=['provider', 'external_id'], name="core_wh_provider_ext_idx"), models.Index(fields=['provider', '-received_at'], name="core_wh_provider_rcv_idx")]

    def __str__(self):
        return f"{self.provider}:{self.event_key}"


class GoogleIdentity(models.Model):
    """Durable mapping from a verified Google OIDC subject to one AlgoBot user."""

    user = models.ForeignKey(
        User, on_delete=models.CASCADE, related_name="google_identities"
    )
    provider = models.CharField(max_length=32, default="google")
    subject = models.CharField(max_length=255)
    email = models.EmailField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["provider", "subject"],
                name="core_google_provider_subject_uniq",
            ),
            models.UniqueConstraint(
                fields=["user", "provider"],
                name="core_google_user_provider_uniq",
            ),
        ]
        indexes = [models.Index(fields=["user", "provider"], name="core_google_user_prov_idx")]

    def __str__(self):
        return f"{self.provider} identity for user {self.user_id}"


class TrustedDevice(models.Model):
    """User-approved browser trust record; bearer token is stored only as a hash."""
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="trusted_devices")
    name = models.CharField(max_length=100, default="Trusted browser")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-last_seen_at", "-created_at"]
        indexes = [models.Index(fields=["user", "revoked_at"], name="core_trust_user_rev_idx")]

    def __str__(self):
        return f"{self.name} for user {self.user_id}"


class DurableJob(models.Model):
    """Database-authoritative asynchronous work with lease recovery."""
    STATUS_CHOICES = [("pending", "Pending"), ("running", "Running"), ("succeeded", "Succeeded"), ("failed", "Failed"), ("expired", "Expired")]
    task_name = models.CharField(max_length=255, db_index=True)
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="pending", db_index=True)
    priority = models.PositiveSmallIntegerField(default=5, db_index=True)
    attempts = models.PositiveSmallIntegerField(default=0)
    scheduled_at = models.DateTimeField(default=timezone.now, db_index=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    locked_at = models.DateTimeField(null=True, blank=True, db_index=True)
    worker_id = models.CharField(max_length=128, blank=True)
    result = models.JSONField(null=True, blank=True)
    error = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["status", "scheduled_at", "priority"], name="core_job_claim_idx")]
        ordering = ["priority", "scheduled_at", "id"]
