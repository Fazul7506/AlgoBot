import asyncio
import logging
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import user_passes_test
from django.shortcuts import redirect, render
from django.http import JsonResponse
from django.views.decorators.http import require_GET, require_POST
from django.db.models import Avg
from django.utils import timezone
from rest_framework import decorators, permissions, response, status, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework_simplejwt.authentication import JWTAuthentication

from apps.brokers.models import BrokerAccount
from apps.brokers.services import async_broker_adapter
from apps.market_data.models import Candle, MarketSnapshot, Tick
from apps.market_data.services import MarketDataService
from apps.core.account_context import get_active_account
from apps.core.permissions import BrokerOnboardingRequired
from .models import AIModel, AIRecommendation, AnomalyEvent, FeatureVector, MarketRegime, ModelVersion, Prediction, PredictionOutcome, TrainingJob
from .serializers import AIModelSerializer, AIRecommendationSerializer, AnomalyEventSerializer, FeatureVectorSerializer, MarketRegimeSerializer, ModelVersionSerializer, PredictionSerializer, TrainingJobSerializer
from .services import AIEngine, ExplainabilityService, TrainingService
from .validators import validate_feature_context

logger = logging.getLogger(__name__)


class JWTAuthenticatedPermission(permissions.IsAuthenticated):
    """Fail closed for browser/API AI requests."""
    message = "Authentication credentials are required for AI analysis."

    def has_permission(self, request, view):
        return bool(request.user and request.user.is_authenticated)


class StaffOnlyPermission(permissions.IsAdminUser):
    """Internal model governance and read-only controls are staff-only."""
    message = "AI governance is restricted to staff."


class SuperuserOnlyPermission(permissions.IsAdminUser):
    """Model training dispatch is reserved for Django administrators."""
    message = "AI model training is restricted to administrators."

    def has_permission(self, request, view):
        return bool(super().has_permission(request, view) and request.user.is_superuser)


class AIModelViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = AIModel.objects.order_by("-created_at", "-id")
    serializer_class = AIModelSerializer
    # Model catalog metadata is non-trading; keep it available to authenticated
    # users while gating predictions, recommendations, and execution APIs.
    permission_classes = [JWTAuthenticatedPermission]


class ModelVersionViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = ModelVersion.objects.select_related("model").all()
    serializer_class = ModelVersionSerializer
    permission_classes = [StaffOnlyPermission]


class PredictionViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = PredictionSerializer
    permission_classes = [JWTAuthenticatedPermission, BrokerOnboardingRequired]

    def get_queryset(self):
        return Prediction.objects.filter(user=self.request.user).select_related("user")


class RecommendationViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AIRecommendationSerializer
    permission_classes = [JWTAuthenticatedPermission, BrokerOnboardingRequired]

    def get_queryset(self):
        return AIRecommendation.objects.filter(user=self.request.user).select_related("user")


class MarketRegimeViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = MarketRegimeSerializer
    permission_classes = [JWTAuthenticatedPermission, BrokerOnboardingRequired]

    def get_queryset(self):
        return MarketRegime.objects.filter(user=self.request.user).select_related("user")


class FeatureVectorViewSet(viewsets.ReadOnlyModelViewSet):
    queryset = FeatureVector.objects.all()
    serializer_class = FeatureVectorSerializer
    permission_classes = [StaffOnlyPermission]


class AnomalyViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = AnomalyEventSerializer
    permission_classes = [JWTAuthenticatedPermission, BrokerOnboardingRequired]

    def get_queryset(self):
        return AnomalyEvent.objects.filter(user=self.request.user).select_related("user")


class TrainingJobViewSet(viewsets.ReadOnlyModelViewSet):
    serializer_class = TrainingJobSerializer
    permission_classes = [JWTAuthenticatedPermission, BrokerOnboardingRequired]

    def get_queryset(self):
        return TrainingJob.objects.filter(user=self.request.user).select_related("model", "user")


@decorators.api_view(["GET"])
@decorators.permission_classes([StaffOnlyPermission])
@decorators.authentication_classes([JWTAuthentication, SessionAuthentication])
def model_governance(request):
    model_id = request.query_params.get("model_id")
    versions = ModelVersion.objects.select_related("model")
    if model_id:
        versions = versions.filter(model_id=model_id)
    recent_cutoff = timezone.now() - timedelta(days=30)
    predictions = Prediction.objects.filter(created_at__gte=recent_cutoff)
    resolved = PredictionOutcome.objects.filter(prediction__in=predictions, correct__isnull=False)
    total = resolved.count()
    correct = resolved.filter(correct=True).count()
    accuracy = (correct / total) if total else None
    calibration = {
        "sample_size": total,
        "accuracy": round(accuracy, 6) if accuracy is not None else None,
        "mean_confidence": round(float(resolved.aggregate(v=Avg("prediction__confidence"))["v"] or 0), 6) if total else None,
        "status": "available" if total else "insufficient_data",
    }
    seven_day_cutoff = timezone.now() - timedelta(days=7)
    recent_predictions = Prediction.objects.filter(created_at__gte=seven_day_cutoff)
    recent_outcomes = PredictionOutcome.objects.filter(
        prediction__in=recent_predictions,
        resolved_at__isnull=False,
        correct__isnull=False,
    )
    recent_outcome_count = recent_outcomes.count()
    recent_correct_count = recent_outcomes.filter(correct=True).count()
    recent_avg_return = recent_outcomes.aggregate(v=Avg("actual_return"))["v"] if recent_outcome_count else None
    recent_avg_confidence = recent_outcomes.aggregate(v=Avg("prediction__confidence"))["v"] if recent_outcome_count else None
    performance_7d = {
        "total_signals": recent_predictions.count(),
        "correct_signals": recent_correct_count if recent_outcome_count else None,
        "resolved_signals": recent_outcome_count,
        "accuracy": round(recent_correct_count / recent_outcome_count, 6) if recent_outcome_count else None,
        "average_confidence": round(float(recent_avg_confidence), 6) if recent_avg_confidence is not None else None,
        "average_return": round(float(recent_avg_return), 6) if recent_avg_return is not None else None,
        "status": "available" if recent_outcome_count else "insufficient_data",
    }
    latest_features = FeatureVector.objects.filter(timestamp__gte=recent_cutoff).count()
    previous_features = FeatureVector.objects.filter(timestamp__lt=recent_cutoff, timestamp__gte=recent_cutoff - timedelta(days=30)).count()
    drift = {
        "status": "available" if latest_features and previous_features else "insufficient_data",
        "recent_feature_vectors": latest_features,
        "previous_period_feature_vectors": previous_features,
    }
    return response.Response({
        "models": AIModelSerializer(AIModel.objects.order_by("-created_at", "-id"), many=True).data,
        "versions": ModelVersionSerializer(versions, many=True).data,
        "calibration": calibration,
        "performance_7d": performance_7d,
        "drift": drift,
        "governance": {"live_trading_authority": False, "role": "research_and_advisory"},
    })


@decorators.api_view(["POST"])
@decorators.permission_classes([SuperuserOnlyPermission])
@decorators.authentication_classes([JWTAuthentication, SessionAuthentication])
def train(request):
    from .training import normalize_accuracy_floor

    try:
        min_accuracy = normalize_accuracy_floor(request.data.get("min_accuracy", 0.52))
        round_trip_cost_bps = float(request.data.get("round_trip_cost_bps", 0))
    except (TypeError, ValueError, OverflowError):
        return response.Response(
            {"detail": "Provide an accuracy floor from 50% to 60% and a positive round-trip cost estimate.", "code": "INVALID_TRAINING_PARAMETERS"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    if not 0 < round_trip_cost_bps <= 500:
        return response.Response(
            {"detail": "Round-trip cost estimate must be greater than zero and no more than 500 basis points.", "code": "INVALID_TRAINING_COST"},
            status=status.HTTP_400_BAD_REQUEST,
        )
    try:
        job = TrainingService().train(
            mode=request.data.get("mode", "manual"),
            symbol=request.data.get("symbol"),
            timeframe=request.data.get("timeframe", "M1"),
            min_accuracy=min_accuracy,
            round_trip_cost_bps=round_trip_cost_bps,
        )
        if job is not None:
            job.user = request.user
            job.save(update_fields=["user"])
        return response.Response(TrainingJobSerializer(job).data, status=status.HTTP_201_CREATED)
    except Exception as exc:
        logger.exception("AI training request failed")
        return response.Response({"detail": str(exc), "code": "AI_TRAINING_UNAVAILABLE"}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


@user_passes_test(lambda user: user.is_authenticated and user.is_active and user.is_staff and user.is_superuser, login_url="/login/")
def ai_training_page(request):
    """Superuser-only workspace for explicit manual model-training runs."""
    from django.db.models import Avg, Sum

    timeframe_choices = ("M1", "M5", "M15", "M30", "H1", "H4", "D1")
    catalogue = MarketDataService.symbols.catalogue(active=True, tradable=True)
    symbols = list(catalogue.order_by("symbol").values_list("symbol", flat=True))

    if request.method == "POST":
        symbol = str(request.POST.get("symbol") or "").strip()
        timeframe = str(request.POST.get("timeframe") or "M1").strip().upper()
        raw_accuracy = request.POST.get("min_accuracy", "0.52")
        raw_cost_bps = request.POST.get("round_trip_cost_bps", "0")
        from .training import normalize_accuracy_floor
        try:
            min_accuracy = normalize_accuracy_floor(raw_accuracy)
        except (TypeError, ValueError, OverflowError):
            min_accuracy = -1
        try:
            round_trip_cost_bps = float(raw_cost_bps)
        except (TypeError, ValueError):
            round_trip_cost_bps = -1
        if symbol != "__ALL__" and symbol not in symbols:
            messages.error(request, "Choose an active, tradable instrument from the broker market catalogue.")
        elif timeframe not in timeframe_choices:
            messages.error(request, "Choose a supported training timeframe.")
        elif not 0.50 <= min_accuracy <= 0.60:
            messages.error(request, "Diagnostic accuracy floor must be between 50% and 60%. Choose a value from the slider.")
        elif not 0 < round_trip_cost_bps <= 500:
            messages.error(request, "Provide a positive round-trip cost estimate up to 500 basis points; zero-cost promotion is disabled.")
        else:
            try:
                from .tasks import run_manual_training
                selected_symbol = None if symbol == "__ALL__" else symbol
                now = timezone.now()
                job = TrainingJob.objects.create(
                    user=request.user, status="pending", started_at=now,
                    metrics={
                        "mode": "manual", "symbol": selected_symbol, "timeframe": timeframe,
                        "min_accuracy": min_accuracy, "round_trip_cost_bps": round_trip_cost_bps, "cost_assumption_source": "administrator_supplied_estimate", "symbols_total": 1 if selected_symbol else len(symbols),
                        "completed_symbols": 0, "trained": 0, "skipped": 0,
                        "progress_percent": 0, "results": {},
                    },
                )
                run_manual_training.delay(job.pk, request.user.pk, selected_symbol, timeframe, min_accuracy, round_trip_cost_bps)
                messages.success(request, "Manual training was queued. Track its live progress and per-instrument results below.")
            except Exception:
                logger.exception("Manual AI model training dispatch failed", extra={"symbol": symbol, "timeframe": timeframe, "user_id": request.user.pk})
                if "job" in locals():
                    job.status = "failed"
                    job.completed_at = timezone.now()
                    job.metrics = {**(job.metrics or {}), "error": "The internal training queue did not accept this manual run.", "progress_percent": 0}
                    job.save(update_fields=["status", "completed_at", "metrics"])
                messages.error(request, "The internal training queue is unavailable. No training was started; check worker and queue health.")
        return redirect("ai_training_page")

    models = list(AIModel.objects.order_by("-created_at", "-id")[:20])
    for model in models:
        model.accuracy_percent = round(float(model.accuracy or 0) * 100, 1)
    jobs = list(TrainingJob.objects.filter(user=request.user).select_related("model").order_by("-started_at", "-id")[:12])
    for job in jobs:
        job.accuracy_percent = round(float((job.metrics or {}).get("accuracy") or 0) * 100, 1)
    model_stats = AIModel.objects.aggregate(average_accuracy=Avg("accuracy"))
    job_stats = TrainingJob.objects.filter(user=request.user).aggregate(total_seconds=Sum("duration"))
    chart_models = list(AIModel.objects.exclude(accuracy__isnull=True).order_by("created_at", "id")[:12])
    chart_points = []
    for index, model in enumerate(chart_models):
        x = 16 + (284 * index / max(1, len(chart_models) - 1))
        y = 160 - (float(model.accuracy) * 140)
        chart_points.append({"x": round(x, 1), "y": round(y, 1), "accuracy": round(float(model.accuracy) * 100, 1), "name": model.name})
    chart_svg_points = " ".join(f"{point['x']},{point['y']}" for point in chart_points)
    latest_batch_results = (jobs[0].metrics or {}).get("results", {}) if jobs and isinstance((jobs[0].metrics or {}).get("results", {}), dict) else {}
    from apps.ai_engine.services import ExecutionQualityReviewService
    execution_quality = ExecutionQualityReviewService().summarize(request.user)
    return render(request, "ai_engine/training.html", {
        "symbols": symbols, "timeframe_choices": timeframe_choices, "models": models, "training_jobs": jobs,
        "execution_quality": execution_quality,
        "total_models": AIModel.objects.count(),
        "active_models": AIModel.objects.filter(status__in=("active", "champion")).count(),
        "average_accuracy": (round(float(model_stats["average_accuracy"]) * 100, 1) if model_stats["average_accuracy"] is not None else None),
        "total_training_seconds": job_stats["total_seconds"] or 0,
        "latest_training_job": jobs[0] if jobs else None,
        "accuracy_chart_points": chart_points,
        "accuracy_chart_svg_points": chart_svg_points,
        "latest_accuracy_percent": chart_points[-1]["accuracy"] if chart_points else None,
        "latest_batch_results": latest_batch_results,
        "catalogue_count": len(symbols),
        "latest_training_progress": int((jobs[0].metrics or {}).get("progress_percent", 0)) if jobs else 0,
    })


@user_passes_test(lambda user: user.is_authenticated and user.is_active and user.is_staff and user.is_superuser, login_url="/login/")
@require_GET
def ai_training_status(request):
    job = TrainingJob.objects.filter(user=request.user).order_by("-started_at", "-id").first()
    if job is None:
        return JsonResponse({"status": "idle", "progress_percent": 0, "completed_symbols": 0, "symbols_total": 0})
    metrics = job.metrics or {}
    return JsonResponse({
        "id": job.pk, "status": job.status,
        "progress_percent": int(metrics.get("progress_percent", 0) or 0),
        "completed_symbols": int(metrics.get("completed_symbols", 0) or 0),
        "symbols_total": int(metrics.get("symbols_total", 0) or 0),
        "trained": int(metrics.get("trained", 0) or 0),
        "skipped": int(metrics.get("skipped", 0) or 0),
        "current_symbol": metrics.get("current_symbol"),
        "error": metrics.get("error"),
    })


@user_passes_test(lambda user: user.is_authenticated and user.is_active and user.is_staff and user.is_superuser, login_url="/login/")
@require_GET
def ai_mission_control_snapshot(request):
    """Return persisted market telemetry and operator-control state."""
    from .mission_control import build_mission_control_snapshot
    from apps.risk.models import ExecutionControl

    snapshot = build_mission_control_snapshot(user=request.user)
    control = ExecutionControl.global_control()
    snapshot["execution_controls"] = {
        "shadow_mode": control.shadow_mode,
        "pause_new_entries": control.pause_new_entries,
        "emergency_kill_switch": control.emergency_kill_switch,
        "updated_at": control.updated_at.isoformat(),
    }
    return JsonResponse(snapshot)


@user_passes_test(lambda user: user.is_authenticated and user.is_active and user.is_staff and user.is_superuser, login_url="/login/")
@require_POST
def ai_mission_control_update_controls(request):
    """Persist operator controls with an immutable audit event; CSRF remains enabled."""
    import json
    from django.db import transaction
    from apps.risk.models import ExecutionControl, ExecutionControlEvent

    allowed = {"shadow_mode", "pause_new_entries", "emergency_kill_switch"}
    try:
        payload = json.loads(request.body.decode("utf-8") or "{}")
    except (UnicodeDecodeError, ValueError):
        return JsonResponse({"status": "error", "detail": "Invalid JSON payload."}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({"status": "error", "detail": "JSON payload must be an object."}, status=400)
    changes = payload.get("controls")
    if not isinstance(changes, dict) or not changes or set(changes) - allowed:
        return JsonResponse({"status": "error", "detail": "Provide one or more supported execution controls."}, status=400)
    if any(not isinstance(value, bool) for value in changes.values()):
        return JsonResponse({"status": "error", "detail": "Execution-control values must be boolean."}, status=400)
    reason = str(payload.get("reason") or "").strip()[:500]
    with transaction.atomic():
        control = ExecutionControl.objects.select_for_update().get_or_create(singleton_key="global")[0]
        previous = {
            "shadow_mode": control.shadow_mode,
            "pause_new_entries": control.pause_new_entries,
            "emergency_kill_switch": control.emergency_kill_switch,
        }
        for key, value in changes.items():
            setattr(control, key, value)
        control.updated_by = request.user
        control.save(update_fields=[*changes.keys(), "updated_by", "updated_at"])
        current = {
            "shadow_mode": control.shadow_mode,
            "pause_new_entries": control.pause_new_entries,
            "emergency_kill_switch": control.emergency_kill_switch,
        }
        if previous != current:
            ExecutionControlEvent.objects.create(
                control=control, changed_by=request.user,
                previous_state=previous, new_state=current, reason=reason,
            )
    return JsonResponse({"status": "saved", "controls": current, "updated_at": control.updated_at.isoformat()})


def _discover_symbol(request, account=None):
    """Resolve only symbols active for the selected broker's catalogue."""
    symbol = str(request.data.get("symbol") or "").strip()
    broker_type = getattr(getattr(account, "broker", None), "broker_type", None)
    if not broker_type:
        raise ValueError("Select a connected broker account before choosing an instrument.")
    catalogue = MarketDataService.symbols.catalogue(
        broker=broker_type, active=True, tradable=True,
    )
    if symbol:
        if not catalogue.filter(symbol=symbol).exists():
            raise ValueError("The selected instrument is not supported and tradable for the connected broker account.")
        return symbol
    return catalogue.values_list("symbol", flat=True).first()


def _connected_account(user, request=None):
    """Resolve only the canonical account selected by the authenticated session/request."""
    return get_active_account(user, request=request)


async def _bounded_market_data(account, symbol):
    adapter = await async_broker_adapter(account)
    return await asyncio.wait_for(adapter.get_market_data(symbol), timeout=7.0)


def _persisted_market_context(symbol, timeframe):
    """Return fresh broker-ingested data; never fabricate browser market data.

    The AI API uses its historical model convention (M1/H1/etc.), while the
    canonical market-data store uses broker/candle labels (1m/1h/etc.). Keep
    that translation at this boundary so AI analysis uses the selected chart
    timeframe without creating a second candle taxonomy.
    """
    max_age = int(getattr(settings, "BROKER_MARKET_DATA_MAX_AGE_SECONDS", 30))
    now = timezone.now()
    tick = Tick.objects.filter(symbol__symbol=symbol).order_by("-epoch", "-received_at").first()
    raw_timeframe = str(timeframe or "M1").strip()
    aliases = {"TICK": "tick"}
    if raw_timeframe.upper() not in aliases:
        import re
        match = re.fullmatch(r"([SMHD])(\d+)", raw_timeframe.upper())
        if match:
            unit, amount = match.groups()
            aliases[raw_timeframe.upper()] = f"{amount}{unit.lower()}"
    candle_timeframe = aliases.get(raw_timeframe.upper(), raw_timeframe.lower())
    candles = list(reversed(list(Candle.objects.filter(symbol__symbol=symbol, timeframe=candle_timeframe).order_by("-epoch")[:60])))
    candle_payload = [{"open": float(c.open), "high": float(c.high), "low": float(c.low), "close": float(c.close), "volume": float(c.volume or 0), "epoch": c.epoch} for c in candles]
    if tick is not None:
        age = max(0, (now - tick.received_at).total_seconds())
        if age <= max_age:
            price = float(tick.quote)
            return {"market_data": {"close": price, "open": price, "high": price, "low": price, "bid": float(tick.bid) if tick.bid is not None else None, "ask": float(tick.ask) if tick.ask is not None else None, "spread": float(tick.spread or 0), "volume": float(tick.volume or 0), "source": "persisted_broker_tick", "age_seconds": round(age, 3)}, "candles": candle_payload}
    snapshot = MarketSnapshot.objects.filter(symbol__symbol=symbol).first()
    if snapshot is not None:
        age = max(0, (now - snapshot.timestamp).total_seconds())
        if age <= max_age:
            price = float(snapshot.last_price)
            return {"market_data": {"close": price, "open": price, "high": float(snapshot.high or price), "low": float(snapshot.low or price), "bid": float(snapshot.bid) if snapshot.bid is not None else None, "ask": float(snapshot.ask) if snapshot.ask is not None else None, "spread": float(snapshot.spread or 0), "volume": float(snapshot.volume or 0), "source": "persisted_market_snapshot", "age_seconds": round(age, 3)}, "candles": candle_payload}
    return None


def _broker_market_context(account, symbol):
    tick = asyncio.run(_bounded_market_data(account, symbol))
    price = tick.get("price", tick.get("quote"))
    if price is None:
        raise ValueError("Broker returned no usable market price for the selected symbol.")
    price = float(price)
    bid = float(tick["bid"]) if tick.get("bid") is not None else None
    ask = float(tick["ask"]) if tick.get("ask") is not None else None
    return {"market_data": {"close": price, "open": price, "high": price, "low": price, "bid": bid, "ask": ask, "spread": (ask - bid) if ask is not None and bid is not None else 0.0, "source": "live_broker_tick"}}


@decorators.api_view(["POST"])
@decorators.permission_classes([JWTAuthenticatedPermission, BrokerOnboardingRequired])
@decorators.authentication_classes([JWTAuthentication, SessionAuthentication])
def predict(request):
    if not isinstance(request.data, dict):
        return response.Response({"detail": "A JSON object is required.", "code": "AI_CONTEXT_INVALID"}, status=status.HTTP_400_BAD_REQUEST)
    try:
        account = _connected_account(request.user, request=request)
        if not account:
            return response.Response({"detail": "Connect a broker before requesting AI analysis.", "code": "NO_CONNECTED_BROKER"}, status=status.HTTP_409_CONFLICT)
        symbol = _discover_symbol(request, account=account)
        if not symbol:
            return response.Response({"detail": "No active tradable instruments are available for the selected broker account. Synchronize its market catalogue first.", "code": "NO_ACTIVE_MARKET"}, status=status.HTTP_409_CONFLICT)
        timeframe = str(request.data.get("timeframe") or "M1").upper()
        raw_context = _persisted_market_context(symbol, timeframe)
        context_source = raw_context.get("market_data", {}).get("source", "persisted_broker_tick") if raw_context else "live_broker_tick"
        if raw_context is None:
            raw_context = _broker_market_context(account, symbol)
        ctx = validate_feature_context(raw_context)
        result = AIEngine().analyze(symbol, timeframe, ctx, user=request.user)
        prediction = result["prediction"]
        recommendation = result["recommendation"]
        regime = result["regime"]
        prediction.user = request.user
        prediction.save(update_fields=["user"])
        recommendation.user = request.user
        recommendation.save(update_fields=["user"])
        regime.user = request.user
        regime.save(update_fields=["user"])
        return response.Response({"symbol": symbol, "timeframe": timeframe, "broker": account.broker.name, "account_id": account.account_id, "market_context_source": context_source, "prediction": PredictionSerializer(prediction).data, "recommendation": AIRecommendationSerializer(recommendation).data, "regime": MarketRegimeSerializer(regime).data, "explainability": result["explainability"]})
    except (ValueError, TypeError) as exc:
        return response.Response({"detail": str(exc), "code": "AI_CONTEXT_INVALID"}, status=status.HTTP_400_BAD_REQUEST)
    except asyncio.TimeoutError:
        return response.Response({"detail": "Connected broker market data timed out; the last known data was not fabricated.", "code": "BROKER_MARKET_DATA_TIMEOUT"}, status=status.HTTP_504_GATEWAY_TIMEOUT)
    except Exception:
        error_id = f"ai-{int(timezone.now().timestamp())}"
        logger.exception("AI decision engine failed", extra={"error_id": error_id})
        return response.Response({"detail": "AI analysis failed on the server.", "code": "AI_INFERENCE_FAILED", "error_id": error_id}, status=status.HTTP_503_SERVICE_UNAVAILABLE)


@decorators.api_view(["GET"])
@decorators.permission_classes([JWTAuthenticatedPermission, BrokerOnboardingRequired])
@decorators.authentication_classes([JWTAuthentication, SessionAuthentication])
def explain(request):
    symbol = str(request.query_params.get("symbol") or "").strip()
    timeframe = str(request.query_params.get("timeframe") or "M1").upper()
    if not symbol:
        return response.Response({"detail": "symbol is required"}, status=status.HTTP_400_BAD_REQUEST)
    prediction = Prediction.objects.filter(
        user=request.user, symbol=symbol, timeframe=timeframe
    ).order_by("-created_at").first()
    features = (prediction.payload or {}).get("feature_values") if prediction else None
    if not isinstance(features, dict) or not features:
        return response.Response(
            {"detail": "No user-scoped AI feature context is available for this market yet."},
            status=status.HTTP_404_NOT_FOUND,
        )
    return response.Response(ExplainabilityService().explain(features, prediction))
