"""ASGI entrypoint for HTTP and authenticated WebSocket traffic."""

import json
import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "deriv_platform.settings")

from channels.auth import AuthMiddlewareStack
from channels.routing import ProtocolTypeRouter, URLRouter
from django.core.asgi import get_asgi_application


django_asgi_application = get_asgi_application()

from .routing import websocket_urlpatterns  # noqa: E402


class RenderLivenessASGIMiddleware:
    """Answer Render's liveness probe without waiting for Django's sync pool.

    The liveness route deliberately does not check databases, Redis, broker
    state, or worker health. Those belong to readiness/operational checks.
    """

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") == "http" and scope.get("path") == "/health/":
            payload = {"status": "ok", "service": "algobot"}
            commit = os.getenv("RENDER_GIT_COMMIT", "").strip().lower()
            if 7 <= len(commit) <= 64 and all(
                character in "0123456789abcdef" for character in commit
            ):
                payload["commit"] = commit
            body = json.dumps(payload, separators=(",", ":")).encode("utf-8")
            headers = [
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
            ]
            await send({"type": "http.response.start", "status": 200, "headers": headers})
            await send({
                "type": "http.response.body",
                "body": b"" if scope.get("method") == "HEAD" else body,
            })
            return
        await self.app(scope, receive, send)


application = RenderLivenessASGIMiddleware(
    ProtocolTypeRouter(
        {
            "http": django_asgi_application,
            "websocket": AuthMiddlewareStack(URLRouter(websocket_urlpatterns)),
        }
    )
)
