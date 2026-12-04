"""
API key check for every route except the open ones.

Default-deny: a request needs `X-Api-Key: <PRINTBOT_API_KEY>` unless its path is
in OPEN_PATHS. A route added later is therefore protected without anyone
remembering to protect it, and that covers /docs and /openapi.json too.

The check is off when PRINTBOT_API_KEY is empty, so local development and the
simulator work without a key.

Plain ASGI on purpose, not BaseHTTPMiddleware: the webhook and print routes hand
their work to background tasks, and this must not sit in the way of those.
"""

import hmac
import os

from starlette.responses import JSONResponse

from logger import setup_logger

logger = setup_logger(__name__)

API_KEY_ENV = "PRINTBOT_API_KEY"
API_KEY_HEADER = b"x-api-key"

# /health carries nothing private. The webhook has its own HMAC check
# (SMSGATE_SIGNING_KEY) and the phone cannot send a custom header.
OPEN_PATHS = frozenset({"/health", "/webhook/sms-gate"})

# A caller inside the container (the compose healthcheck, `docker exec ... python`)
# connects over loopback. Whoever can do that can already read the key from the
# environment, so asking for it adds nothing. Everything from outside the
# container, the Cloudflare tunnel and the published port 8000 included, arrives
# from the Docker bridge gateway and never from loopback.
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1"})


def configured_key() -> str:
    return os.getenv(API_KEY_ENV, "").strip()


class ApiKeyMiddleware:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        reason = self._rejection(scope)
        if reason is None:
            await self.app(scope, receive, send)
            return

        client = scope.get("client")
        logger.warning(
            "API key rejected (%s): %s %s from %s",
            reason,
            scope.get("method", "?"),
            scope.get("path", "?"),
            client[0] if client else "?",
        )
        response = JSONResponse(
            {"detail": "Invalid or missing API key"}, status_code=401
        )
        await response(scope, receive, send)

    @staticmethod
    def _rejection(scope):
        """Why this request is refused, or None when it may pass."""
        expected = configured_key()
        if not expected:
            return None
        if scope.get("path") in OPEN_PATHS:
            return None
        client = scope.get("client")
        if client and client[0] in LOOPBACK_HOSTS:
            return None

        supplied = None
        for name, value in scope.get("headers") or ():
            if name == API_KEY_HEADER:
                supplied = value
                break
        if supplied is None:
            return "missing"
        if not hmac.compare_digest(supplied.strip(), expected.encode("utf-8")):
            return "invalid"
        return None
