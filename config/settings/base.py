"""Django base settings shared across environments.

Environment-specific modules (notably ``production.py``) override security and
infrastructure settings. Keep this module safe for local development while
never providing a production-usable secret fallback.
"""

import os
from datetime import timedelta
from pathlib import Path

from config.settings.utils import env_bool, env_list

BASE_DIR = Path(__file__).resolve().parent.parent.parent
SECRET_KEY = os.getenv("SECRET_KEY", os.getenv("DJANGO_SECRET_KEY", "django-insecure-local-development-only"))
DEBUG = env_bool("DEBUG", env_bool("DJANGO_DEBUG", True))
ALLOW_LIVE_TRADING = env_bool("ALLOW_LIVE_TRADING", True)
# AI-assisted autonomous execution stays on broker demo accounts until explicitly approved.
ALLOW_AI_LIVE_TRADING = env_bool("ALLOW_AI_LIVE_TRADING", False)
# Hard execution-firewall thresholds; all monetary limits remain account-currency scoped.
BROKER_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS = int(os.getenv("BROKER_ACCOUNT_SNAPSHOT_MAX_AGE_SECONDS", "120"))
EXECUTION_MAX_BROKER_LATENCY_MS = int(os.getenv("EXECUTION_MAX_BROKER_LATENCY_MS", "1000"))
EXECUTION_MAX_CONSECUTIVE_LOSSES = int(os.getenv("EXECUTION_MAX_CONSECUTIVE_LOSSES", "5"))
ENABLE_BROKER_ACCOUNT_SWITCH = env_bool("ENABLE_BROKER_ACCOUNT_SWITCH", True)

ALLOWED_HOSTS = env_list("ALLOWED_HOSTS", ["127.0.0.1", "localhost", "testserver", "algobot.dpdns.org", "www.algobot.dpdns.org", "api.algobot.dpdns.org"])
TIME_ZONE = os.getenv("TIME_ZONE", "UTC")
LANGUAGE_CODE = "en-us"
USE_I18N = True
USE_TZ = True
SECURE_SSL_REDIRECT = env_bool("SECURE_SSL_REDIRECT", False)
SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
SESSION_COOKIE_SECURE = env_bool("SESSION_COOKIE_SECURE", False)
CSRF_COOKIE_SECURE = env_bool("CSRF_COOKIE_SECURE", False)
SESSION_COOKIE_SAMESITE = os.getenv("SESSION_COOKIE_SAMESITE", "Lax")
CSRF_COOKIE_SAMESITE = os.getenv("CSRF_COOKIE_SAMESITE", "Lax")
CSRF_COOKIE_HTTPONLY = False
CSRF_TRUSTED_ORIGINS = env_list("CSRF_TRUSTED_ORIGINS", ["https://algobot.dpdns.org", "https://www.algobot.dpdns.org", "https://api.algobot.dpdns.org"] if os.getenv("ALGO_API_BASE_URL") else [])
CSRF_FAILURE_VIEW = "django.views.csrf.csrf_failure"

INSTALLED_APPS = [
    "daphne", "django.contrib.admin", "django.contrib.auth", "django.contrib.contenttypes",
    "django.contrib.sessions", "django.contrib.messages", "django.contrib.staticfiles",
    "rest_framework", "rest_framework_simplejwt", "rest_framework_simplejwt.token_blacklist", "corsheaders", "django_filters", "apps.core.apps.CoreConfig", "apps.ai_engine", "apps.analysis", "apps.automation", "apps.backtesting", "apps.brokers",
    "apps.copy_trading", "apps.deployment", "apps.developer", "apps.enterprise", "apps.execution",
    "apps.feature_store", "apps.health", "apps.indicators", "apps.market_data", "apps.monitoring", "apps.notifications", "apps.observability",
    "apps.optimization", "apps.portfolio", "apps.risk",
    "apps.smart_money", "apps.strategies", "apps.tenants",
    "apps.training",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware", "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware", "django.middleware.common.CommonMiddleware", "apps.health.middleware.SensitivePathGuardMiddleware", "apps.core.middleware.cloudflare_challenge.CloudflareChallengeQueryMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware", "apps.core.middleware.csrf.APIAwareCsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware", "apps.core.middleware.mission_control.MissionControlRequestLoggingMiddleware", "apps.core.middleware.two_factor_enforcement.TwoFactorEnforcementMiddleware", "apps.core.middleware.broker_onboarding.BrokerOnboardingMiddleware", "apps.developer.middleware.DeveloperAPIMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware", "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "apps.core.middleware.activity_middleware.ActivityMiddleware", "apps.core.middleware.plan_entitlement_middleware.PlanEntitlementMiddleware",
]

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "apps.core.api_authentication.BrokerGateJWTAuthentication",
        "apps.core.api_authentication.BrowserSessionAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "rest_framework.pagination.PageNumberPagination",
    "PAGE_SIZE": 50,
    "DEFAULT_FILTER_BACKENDS": ["django_filters.rest_framework.DjangoFilterBackend", "rest_framework.filters.SearchFilter", "rest_framework.filters.OrderingFilter"],
    "DEFAULT_THROTTLE_CLASSES": ["apps.core.throttling.ResilientAnonRateThrottle", "apps.core.throttling.ResilientUserRateThrottle"],
    "DEFAULT_THROTTLE_RATES": {"anon": "100/hour", "user": "1000/hour"},
    "EXCEPTION_HANDLER": "apps.core.exceptions.custom_exception_handler",
}

SIMPLE_JWT = {
    "ACCESS_TOKEN_LIFETIME": timedelta(hours=1), "REFRESH_TOKEN_LIFETIME": timedelta(days=7), "ROTATE_REFRESH_TOKENS": True, "BLACKLIST_AFTER_ROTATION": True, "ALGORITHM": "HS256", "SIGNING_KEY": SECRET_KEY,
}

CORS_ALLOWED_ORIGINS = env_list(
    "CORS_ALLOWED_ORIGINS",
    ["http://127.0.0.1:3000", "http://localhost:3000", "http://127.0.0.1:8000", "http://localhost:8000", "https://algobot.dpdns.org", "https://www.algobot.dpdns.org"]
    if os.getenv("ALGO_API_BASE_URL")
    else ["http://127.0.0.1:3000", "http://localhost:3000", "http://127.0.0.1:8000", "http://localhost:8000"],
)
CORS_ALLOW_CREDENTIALS = True

TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.debug", "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth", "django.contrib.messages.context_processors.messages",
        "apps.core.context_processors.algobot_romantic_splash",
    ]},
}]

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {"default": {"BACKEND": "django.core.files.storage.FileSystemStorage"}, "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage" if DEBUG else "whitenoise.storage.CompressedManifestStaticFilesStorage"}}
MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"

# Cloudinary credentials are supplied by the deployment environment.
CLOUDINARY_URL = os.getenv("CLOUDINARY_URL", "").strip()
if CLOUDINARY_URL:
    import cloudinary
    cloudinary.config(cloudinary_url=CLOUDINARY_URL, secure=True)

from config.settings.database import *  # noqa: E402,F403
from config.settings.cache import *  # noqa: E402,F403
from config.settings.email import *  # noqa: E402,F403
from config.settings.broker import *  # noqa: E402,F403
from config.settings.security import *  # noqa: E402,F403
from config.settings.logging import *  # noqa: E402,F403
from config.settings.celery import *  # noqa: E402,F403
from config.settings.payment import *  # noqa: E402,F403

# Keep authenticated browser sessions in the shared Redis cache while retaining
# Django's database fallback and durable session records. This prevents every
# authenticated request from needing a fresh PostgreSQL session lookup.
SESSION_ENGINE = (
    os.getenv("SESSION_ENGINE", "").strip()
    or (
        "django.contrib.sessions.backends.cached_db"
        if USE_REDIS
        else "django.contrib.sessions.backends.db"
    )
)
SESSION_CACHE_ALIAS = "default"

ROOT_URLCONF = "deriv_platform.urls"
WSGI_APPLICATION = "deriv_platform.wsgi.application"
ASGI_APPLICATION = "deriv_platform.asgi.application"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
# channels_redis otherwise uses redis-py's default async pool ceiling, which is
# far too large for a shared hosted Redis account. Bound each ASGI process's
# channel-layer pool independently from the synchronous Django/Celery pools.
try:
    REDIS_CHANNEL_MAX_CONNECTIONS = max(1, int(os.getenv("REDIS_CHANNEL_MAX_CONNECTIONS", "2")))
except (TypeError, ValueError):
    REDIS_CHANNEL_MAX_CONNECTIONS = 2

CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer" if USE_REDIS else "channels.layers.InMemoryChannelLayer",
        **(
            {
                "CONFIG": {
                    "hosts": [{"address": REDIS_URL, "max_connections": REDIS_CHANNEL_MAX_CONNECTIONS}],
                }
            }
            if USE_REDIS
            else {}
        ),
    }
}
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
# Bounded JSON assistant attachments may include base64-encoded documents/images.
DATA_UPLOAD_MAX_MEMORY_SIZE = 20 * 1024 * 1024
LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/dashboard/"
LOGOUT_REDIRECT_URL = "/"
GOOGLE_CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID", "")
GOOGLE_CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET", "")
GOOGLE_OAUTH_REDIRECT_URI = os.getenv("GOOGLE_OAUTH_REDIRECT_URI", f'{os.getenv("BASE_URL", "http://127.0.0.1:8000")}/api/notifications/channels/gmail/callback/')
TELEGRAM_BOT_TOKEN = os.getenv("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_BOT_USERNAME = os.getenv("TELEGRAM_BOT_USERNAME", "")
TELEGRAM_WEBHOOK_SECRET = os.getenv("TELEGRAM_WEBHOOK_SECRET", "")
TELEGRAM_MODE = os.getenv("TELEGRAM_MODE", "webhook")
TELEGRAM_API_TIMEOUT = os.getenv("TELEGRAM_API_TIMEOUT", "10")
TELEGRAM_RETRY_MAX_ATTEMPTS = os.getenv("TELEGRAM_RETRY_MAX_ATTEMPTS", "6")
