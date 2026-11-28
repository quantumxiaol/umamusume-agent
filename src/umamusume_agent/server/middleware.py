"""Application-local API authentication and rate limiting."""
import asyncio
import hashlib
import hmac
import logging
from collections import OrderedDict, deque
from math import ceil
from time import monotonic
from typing import Optional
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders

from ..llm_diagnostics import llm_request_scope

logger = logging.getLogger(__name__)


def _get_client_ip(request: Request) -> str:
    # Uvicorn resolves forwarded addresses only for its configured trusted peers.
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def install_api_protection(app: FastAPI, *, settings) -> None:
    """Each app owns its rate-limit buckets and lock (no module globals)."""
    API_ACCESS_KEY = (settings.API_ACCESS_KEY or "").strip()
    API_RATE_LIMIT_ENABLED = settings.API_RATE_LIMIT_ENABLED
    API_RATE_LIMIT_WINDOW_SECONDS = max(1, settings.API_RATE_LIMIT_WINDOW_SECONDS)
    API_RATE_LIMIT_MAX_REQUESTS = max(1, settings.API_RATE_LIMIT_MAX_REQUESTS)
    API_CHAT_RATE_LIMIT_MAX_REQUESTS = max(1, settings.API_CHAT_RATE_LIMIT_MAX_REQUESTS)
    API_AUTH_EXEMPT_PATHS = {"/", "/audio"}
    _CHAT_ENDPOINTS = {
        "/chat",
        "/chat_stream",
        "/director/turn",
        "/director/turn_stream",
        "/stage/turn",
    }
    _rate_limit_buckets: OrderedDict[str, deque[float]] = OrderedDict()
    _rate_limit_lock = asyncio.Lock()

    def _requires_api_key(request: Request) -> bool:
        if request.method == "OPTIONS":
            return False
        if not API_ACCESS_KEY:
            return False
        path = request.url.path
        if path in API_AUTH_EXEMPT_PATHS:
            return False
        return True

    async def _check_rate_limit(request: Request) -> Optional[JSONResponse]:
        if not API_RATE_LIMIT_ENABLED:
            return None

        path = request.url.path
        if request.method == "OPTIONS":
            return None
        if path in API_AUTH_EXEMPT_PATHS:
            return None

        client_ip = _get_client_ip(request)
        is_chat = path in _CHAT_ENDPOINTS or (path.startswith("/director/sessions/") and path.endswith("/regenerate"))
        bucket_key = f"{client_ip}:{'chat' if is_chat else 'default'}"
        max_requests = API_CHAT_RATE_LIMIT_MAX_REQUESTS if is_chat else API_RATE_LIMIT_MAX_REQUESTS
        async with _rate_limit_lock:
            now = monotonic()
            # Buckets are ordered by their last accepted request. Each idle
            # bucket is visited once on expiry, regardless of its client's IP.
            while _rate_limit_buckets:
                oldest = next(iter(_rate_limit_buckets.values()))
                if now - oldest[-1] < API_RATE_LIMIT_WINDOW_SECONDS:
                    break
                _rate_limit_buckets.popitem(last=False)
            bucket = _rate_limit_buckets.setdefault(bucket_key, deque())
            while bucket and (now - bucket[0]) >= API_RATE_LIMIT_WINDOW_SECONDS:
                bucket.popleft()

            if len(bucket) >= max_requests:
                retry_after = max(1, ceil(API_RATE_LIMIT_WINDOW_SECONDS - (now - bucket[0])))
                logger.warning(
                    "API rate limited path=%s bucket=%s client_key=%s limit=%s window_seconds=%s retry_after=%s",
                    path, 'chat' if is_chat else 'default',
                    hashlib.sha256(client_ip.encode()).hexdigest()[:12],
                    max_requests, API_RATE_LIMIT_WINDOW_SECONDS, retry_after,
                )
                return JSONResponse(
                    status_code=429,
                    content={
                        "detail": f"Rate limit exceeded for {path}. Please retry later.",
                        "retry_after": retry_after,
                    },
                    headers={"Retry-After": str(retry_after)},
                )

            bucket.append(now)
            _rate_limit_buckets.move_to_end(bucket_key)

        return None

    class APIProtectionMiddleware:
        """Pure ASGI: a disconnected upload may finish without a response.

        Do not buffer streams or turn cancellation into an HTTP success/error.
        The receive wrapper observes disconnects without consuming extra events.
        """

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            if scope['type'] != 'http':
                return await self.app(scope, receive, send)
            request = Request(scope)
            if _requires_api_key(request):
                provided_key = request.headers.get("x-api-key", "").strip()
                if not hmac.compare_digest(provided_key.encode(), API_ACCESS_KEY.encode()):
                    response = JSONResponse(status_code=401, content={"detail": "Invalid or missing API key."})
                    return await response(scope, receive, send)
            limited = await _check_rate_limit(request)
            if limited is not None:
                return await limited(scope, receive, send)

            request_id = uuid4().hex
            started = monotonic()
            disconnected = completed = response_started = cancelled = False

            async def observe_receive():
                nonlocal disconnected
                message = await receive()
                if message['type'] == 'http.disconnect':
                    disconnected = True
                return message

            async def observe_send(message):
                nonlocal response_started, completed
                if message['type'] == 'http.response.start' and 'x-user-token' in request.headers:
                    MutableHeaders(scope=message)['Cache-Control'] = 'private, no-store'
                await send(message)
                if message['type'] == 'http.response.start':
                    response_started = True
                elif message['type'] == 'http.response.body' and not message.get('more_body', False):
                    completed = True

            try:
                with llm_request_scope(http_request_id=request_id):
                    await self.app(scope, observe_receive, observe_send)
            except asyncio.CancelledError:
                cancelled = True
                raise
            finally:
                if not completed and (disconnected or cancelled):
                    logger.info(
                        "HTTP request cancelled request_id=%s method=%s path=%s reason=%s response_started=%s elapsed_ms=%s",
                        request_id, scope['method'], scope['path'],
                        'client_disconnect' if disconnected else 'task_cancelled', response_started,
                        round((monotonic() - started) * 1000),
                    )

    app.add_middleware(APIProtectionMiddleware)
