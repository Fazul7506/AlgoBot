"""Request outcome telemetry for the staff Mission Control activity stream."""
from __future__ import annotations

import logging
import re
import time

logger = logging.getLogger("algobot.requests")
SLOW_REQUEST_INFO_MS = 1000
SLOW_REQUEST_WARNING_MS = 5000
_IGNORED_PREFIXES = ("/static/", "/media/", "/health/", "/api/monitoring/mission-events/")
_IGNORED_PATHS = {"/favicon.ico"}
_RECONNAISSANCE_PATHS = (
    re.compile(r"^(?:[^/]+/)*(?:\.|%2e)env(?:\.[^/]*)?$", re.IGNORECASE),
    re.compile(
        r"^(?:[^/]+/)*(?:\.aws/credentials|\.git/config|\.docker/\.env|"
        r"\.cursor/mcp\.json|\.claude/settings\.local\.json|"
        r"wp-includes/wlwmanifest\.xml|xmlrpc\.php|actuator/env|config/config\.js)$",
        re.IGNORECASE,
    ),
    re.compile(
        r"^(?:[^/]+/)*(?:application_default_credentials|credentials|"
        r"secrets|appsettings(?:\.[^/]*)?)\.json$",
        re.IGNORECASE,
    ),
    re.compile(r"^(?:[^/]+/)*(?:env\.txt|\.gitlab-ci\.yml|robots\.txt|auth)$", re.IGNORECASE),
)


def _known_reconnaissance_path(path):
    normalized = str(path or "").lstrip("/")
    return any(pattern.fullmatch(normalized) for pattern in _RECONNAISSANCE_PATHS)


class ExpectedRequestNoiseFilter(logging.Filter):
    """Keep routine internet probes out of WARNING while retaining real failures."""

    def filter(self, record):
        request = getattr(record, "request", None)
        path = getattr(request, "path_info", None) or getattr(request, "path", "")
        status_code = getattr(record, "status_code", None)
        if status_code == 401 and str(path).rstrip("/") == "/api/auth/browser-token":
            return False
        if status_code == 404 and (
            _known_reconnaissance_path(path)
            or (str(path).startswith("/static/") and "?v=" in str(path).lower())
            or str(path).lower().startswith((
                "/https:/fonts.googleapis.com/",
                "/https:/fonts.gstatic.com/",
            ))
            or str(path) == "/#app-content"
        ):
            # These are malformed crawler URLs, not valid static requests:
            # query delimiters and URL fragments have been percent-encoded into
            # the path, or an external font URL has lost one slash. A genuine
            # missing static file without these signatures remains WARNING.
            record.levelno = logging.INFO
            record.levelname = "INFO"
        return True


_SECRET = re.compile(r"(?i)(authorization|access[_-]?token|refresh[_-]?token|password|client[_-]?secret|api[_-]?key|secret)(\s*[:=]\s*)(?:bearer\s+)?[^\s,;]+")


def _response_detail(response):
    data = getattr(response, "data", None)
    if isinstance(data, dict):
        value = data.get("user_message") or data.get("message") or data.get("detail") or data.get("error")
        if value is None and int(getattr(response, "status_code", 200) or 200) == 400:
            value = "; ".join(f"{key}: {str(item)[:180]}" for key, item in list(data.items())[:6] if key not in {"code", "error_code"})
    elif isinstance(data, str):
        value = data
    else:
        value = ""
    return _SECRET.sub(r"\1= [REDACTED]", str(value or ""))[:800]


class MissionControlRequestLoggingMiddleware:
    """Persist only failures and slow requests; never log query strings, headers, or bodies."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        request._mission_control_started = time.perf_counter()
        response = self.get_response(request)
        path = getattr(request, "path_info", "/")
        status_code = int(getattr(response, "status_code", 500) or 500)
        expected_anonymous_token_401 = (
            status_code == 401
            and path.rstrip("/") == "/api/auth/browser-token"
            and not bool(getattr(getattr(request, "user", None), "is_authenticated", False))
        )
        if (
            status_code != 404
            and not expected_anonymous_token_401
            and path not in _IGNORED_PATHS
            and not path.startswith(_IGNORED_PREFIXES)
        ):
            elapsed_ms = round((time.perf_counter() - request._mission_control_started) * 1000, 2)
            is_slow = elapsed_ms >= SLOW_REQUEST_INFO_MS
            if status_code >= 400 or is_slow:
                if status_code >= 500:
                    level = logging.ERROR
                elif status_code >= 400 or elapsed_ms >= SLOW_REQUEST_WARNING_MS:
                    level = logging.WARNING
                else:
                    # Requests in the 1–5 second diagnostic band remain
                    # observable without flooding production warning logs.
                    level = logging.INFO
                response_data = getattr(response, "data", None)
                response_data = response_data if isinstance(response_data, dict) else {}
                request_id = str(
                    getattr(request, "request_id", "") or request.headers.get("X-Request-ID", "")
                )[:100]
                error_code = str(
                    response_data.get("code")
                    or response_data.get("error_code")
                    or ("slow_request" if is_slow and status_code < 400 else "")
                )[:100]
                suggested_action = str(response_data.get("suggested_action") or "")[:500]
                category = "api_request"
                outcome = "failed" if status_code >= 400 else "completed"
                logger.log(
                    level,
                    "HTTP_REQUEST_COMPLETED status=%s method=%s path=%s duration_ms=%s request_id=%s detail=%s",
                    status_code, getattr(request, "method", "UNKNOWN"), path, elapsed_ms, request_id, _response_detail(response),
                    extra={
                        "category": category,
                        "status": outcome,
                        "operation_id": request_id or None,
                        "duration_ms": elapsed_ms,
                        "error_category": error_code or (f"http_{status_code}" if status_code >= 400 else None),
                        "resolution": suggested_action or None,
                    },
                )
        return response
