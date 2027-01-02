from django.conf import settings
from django.db import models
from django.utils import timezone

from . import constants as c


class AIModel(models.Model):
    name = models.CharField(max_length=160, db_index=True)
    version = models.CharField(max_length=40, default="1.0.0")
    algorithm = models.CharField(max_length=64, choices=[(x, x.replace("_", " ").title()) for x in c.ALGORITHMS])
    framework = models.CharField(max_length=80, default="sklearn")
    status = models.CharField(max_length=32, choices=[(x, x.title()) for x in c.MODEL_STATUS], default="experimental", db_index=True)
    accuracy = models.FloatField(default=0)
    precision = models.FloatField(default=0)
    recall = models.FloatField(default=0)
    f1_score = models.FloatField(default=0)
    auc = models.FloatField(default=0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("name", "version")
        indexes = [models.Index(fields=["status", "algorithm"])]

    def __str__(self):
        return f"{self.name} v{self.version}"


class ModelVersion(models.Model):
    model = models.ForeignKey(AIModel, on_delete=models.CASCADE, related_name="versions")
    version = models.CharField(max_length=40)
    training_dataset = models.CharField(max_length=255, blank=True)
    feature_set = models.JSONField(default=dict, blank=True)
    hyperparameters = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = ("model", "version")
        ordering = ["-created_at"]


class Prediction(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_predictions", null=True, blank=True)
    symbol = models.CharField(max_length=40, db_index=True)
    timeframe = models.CharField(max_length=16, db_index=True)
    prediction = models.CharField(max_length=64)
    probability = models.FloatField(default=0)
    confidence = models.FloatField(default=0)
    expected_return = models.FloatField(default=0)
    risk_score = models.FloatField(default=0)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "symbol", "timeframe", "-created_at"], name="ai_pr_user_sym_tf_created"),
            models.Index(fields=["symbol", "timeframe", "-created_at"]),
        ]


class PredictionOutcome(models.Model):
    prediction = models.OneToOneField(Prediction, on_delete=models.CASCADE, related_name="outcome")
    actual_direction = models.CharField(max_length=32, blank=True)
    actual_return = models.FloatField(default=0)
    correct = models.BooleanField(null=True, db_index=True)
    horizon_candles = models.PositiveIntegerField(default=1)
    resolved_at = models.DateTimeField(null=True, blank=True, db_index=True)
    details = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-resolved_at"]
        indexes = [models.Index(fields=["correct", "resolved_at"])]


class FeatureVector(models.Model):
    symbol = models.CharField(max_length=40, db_index=True)
    timeframe = models.CharField(max_length=16, db_index=True)
    features = models.JSONField(default=dict)
    feature_hash = models.CharField(max_length=64, unique=True)
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-timestamp"]


class TrainingJob(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_training_jobs", null=True, blank=True)
    model = models.ForeignKey(AIModel, on_delete=models.CASCADE, related_name="training_jobs", null=True, blank=True)
    status = models.CharField(max_length=32, default="pending", db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    duration = models.FloatField(default=0)
    metrics = models.JSONField(default=dict, blank=True)

    class Meta:
        ordering = ["-started_at"]
        indexes = [models.Index(fields=["user", "status", "-started_at"], name="ai_tr_user_status_started")]


class AIRecommendation(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_recommendations", null=True, blank=True)
    symbol = models.CharField(max_length=40, db_index=True)
    recommendation = models.CharField(max_length=32, choices=[(x, x) for x in c.RECOMMENDATIONS])
    confidence = models.FloatField(default=0)
    reason = models.TextField(blank=True)
    evidence = models.JSONField(default=dict, blank=True)
    risk_level = models.CharField(max_length=32, default="medium")
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["user", "symbol", "-timestamp"], name="ai_rec_user_sym_time")]


class MarketRegime(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_market_regimes", null=True, blank=True)
    symbol = models.CharField(max_length=40, db_index=True)
    regime = models.CharField(max_length=32, choices=[(x, x.replace("_", " ").title()) for x in c.REGIMES])
    confidence = models.FloatField(default=0)
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["user", "symbol", "-timestamp"], name="ai_reg_user_sym_time")]


class AnomalyEvent(models.Model):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="ai_anomalies", null=True, blank=True)
    symbol = models.CharField(max_length=40, db_index=True)
    anomaly_type = models.CharField(max_length=64)
    score = models.FloatField(default=0)
    details = models.JSONField(default=dict, blank=True)
    timestamp = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-timestamp"]
        indexes = [models.Index(fields=["user", "symbol", "-timestamp"], name="ai_anom_user_sym_time")]


class SentimentObservation(models.Model):
    """A timestamped sentiment observation suitable for leakage-safe as-of joins."""
    symbol = models.CharField(max_length=40, db_index=True)
    source = models.CharField(max_length=500)
    source_url = models.URLField(max_length=1000, blank=True)
    content_hash = models.CharField(max_length=64)
    published_at = models.DateTimeField(db_index=True)
    compound = models.FloatField()
    positive = models.FloatField()
    neutral = models.FloatField()
    negative = models.FloatField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-published_at"]
        constraints = [
            models.UniqueConstraint(fields=["symbol", "content_hash"], name="ai_sentiment_symbol_content_uniq")
        ]
        indexes = [models.Index(fields=["symbol", "-published_at"], name="ai_sentiment_sym_time_idx")]


class OrderBookSnapshot(models.Model):
    """Verified provider-supplied Level-2 depth; never inferred from candle volume."""
    symbol = models.CharField(max_length=40, db_index=True)
    observed_at = models.DateTimeField(db_index=True)
    bid_volume = models.FloatField()
    ask_volume = models.FloatField()
    imbalance = models.FloatField()
    spread_bps = models.FloatField()

    class Meta:
        ordering = ["-observed_at"]
        indexes = [models.Index(fields=["symbol", "-observed_at"], name="ai_orderbook_sym_time_idx")]


class SignalDecisionEvent(models.Model):
    """Append-only, correlated audit tape for signals through broker outcomes.

    External domain identifiers are retained as strings to avoid introducing
    cross-app migration cycles; the canonical domain tables remain authoritative.
    """
    correlation_id = models.CharField(max_length=80, db_index=True)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="ai_signal_decision_events",
    )
    prediction = models.ForeignKey(
        Prediction, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="decision_events",
    )
    event_type = models.CharField(max_length=48, db_index=True)
    decision = models.CharField(max_length=24, blank=True)
    status = models.CharField(max_length=32, db_index=True)
    reason = models.TextField(blank=True)
    execution_order_id = models.CharField(max_length=80, blank=True, db_index=True)
    broker_order_id = models.CharField(max_length=120, blank=True, db_index=True)
    risk_assessment_id = models.CharField(max_length=80, blank=True)
    broker_report_id = models.CharField(max_length=80, blank=True)
    broker_latency_ms = models.FloatField(null=True, blank=True)
    payload = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["created_at", "id"]
        indexes = [
            models.Index(fields=["correlation_id", "created_at"], name="ai_sig_tape_corr_time_idx"),
            models.Index(fields=["user", "created_at"], name="ai_sig_tape_user_time_idx"),
        ]


class AIModelArtifact(models.Model):
    """Integrity-verified model bytes stored in the existing Supabase database."""

    artifact_key = models.CharField(max_length=512, unique=True)
    legacy_source_uri = models.CharField(max_length=1024, blank=True, default="")
    content = models.BinaryField()
    manifest = models.JSONField(default=dict, blank=True)
    sha256 = models.CharField(max_length=64, db_index=True)
    content_size = models.PositiveBigIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-updated_at"]
        indexes = [models.Index(fields=["sha256", "updated_at"], name="ai_artifact_sha_updated_idx")]

    def __str__(self):
        return f"AI model artifact {self.artifact_key}"
