"""Fail closed when a browser session is invalidated during an in-flight request.

Django deliberately raises SessionInterrupted when a session row disappears
between request loading and response saving (for example, a concurrent logout).
Returning the original response could leak authenticated content after logout;
turn the interrupted response into an unauthenticated response instead.
"""

import logging

from django.conf import settings
from django.contrib.sessions.exceptions import SessionInterrupted
from django.contrib.sessions.middleware import SessionMiddleware
from django.http import JsonResponse, HttpResponseRedirect

logger = logging.getLogger("security")


class ConcurrentSessionMiddleware(SessionMiddleware):
    """Convert concurrent session invalidation into a safe login response."""

    def process_response(self, request, response):
        try:
            return super().process_response(request, response)
        except SessionInterrupted:
            # Do not return the response generated under the now-invalid
            # authentication state. Never log session IDs, cookies or tokens.
            logger.warning(
                "browser_session_invalidated_during_request",
                extra={"path": request.path_info, "method": request.method},
            )
            if request.path_info.startswith(("/api/", "/analysis/")):
                interrupted = JsonResponse(
                    {
                        "status": "error",
                        "code": "session_expired",
                        "detail": "Your session is no longer valid. Sign in again.",
                    },
                    status=401,
                )
            else:
                interrupted = HttpResponseRedirect(settings.LOGIN_URL)

            interrupted.delete_cookie(
                settings.SESSION_COOKIE_NAME,
                path=settings.SESSION_COOKIE_PATH,
                domain=settings.SESSION_COOKIE_DOMAIN,
                samesite=settings.SESSION_COOKIE_SAMESITE,
            )
            return interrupted
