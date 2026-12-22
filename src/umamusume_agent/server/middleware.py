"""Application-local API authentication and rate limiting."""
import asyncio
import hashlib
import hmac
import logging
from collections import OrderedDict, deque
from math import ceil
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import MutableHeaders

from ..llm_diagnostics import llm_request_scope
from .identity import owner_from_token

logger = logging.getLogger(__name__)


def _get_client_ip(request: Request) -> str:
    # Uvicorn resolves forwarded addresses only for its configured trusted peers.
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _retry_after(bucket: deque[float], now: float, window: int, limit: int) -> int:
    while bucket and bucket[0] <= now - window:
        bucket.popleft()
    return max(1, ceil(bucket[0] + window - now)) if len(bucket) >= limit else 0


def install_api_protection(app: FastAPI, *, settings) -> None:
    """Each application worker owns its sliding windows and active generation count."""
    API_ACCESS_KEY = (settings.API_ACCESS_KEY or "").strip()
    API_RATE_LIMIT_ENABLED = settings.API_RATE_LIMIT_ENABLED
    API_RATE_LIMIT_WINDOW_SECONDS = max(1, settings.API_RATE_LIMIT_WINDOW_SECONDS)
    client_limits = {
        'default': max(1, settings.API_RATE_LIMIT_MAX_REQUESTS),
        'chat': max(1, settings.API_CHAT_RATE_LIMIT_MAX_REQUESTS),
    }
    global_limits = {
        'default': max(1, settings.API_GLOBAL_RATE_LIMIT_MAX_REQUESTS),
        'chat': max(1, settings.API_GLOBAL_CHAT_RATE_LIMIT_MAX_REQUESTS),
    }
    max_active_chats = max(1, settings.API_GLOBAL_CHAT_MAX_CONCURRENCY)
    API_AUTH_EXEMPT_PATHS = {"/", "/audio"}
    _CHAT_ENDPOINTS = {
        "/chat",
        "/chat_stream",
        "/director/turn",
        "/director/turn_stream",
        "/stage/turn",
        "/stage/letter",
    }
    client_buckets: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
    global_buckets: dict[str, deque[float]] = {'default': deque(), 'chat': deque()}
    active_chats = 0

    def _requires_api_key(request: Request) -> bool:
        if request.method == "OPTIONS":
            return False
        if not API_ACCESS_KEY:
            return False
        path = request.url.path
        if path in API_AUTH_EXEMPT_PATHS:
            return False
        return True

    def admit(request: Request) -> tuple[JSONResponse | None, bool]:
        # No await between checking and charging the windows/slot on this worker's event loop.
        nonlocal active_chats
        path = request.url.path
        if not API_RATE_LIMIT_ENABLED or request.method == 'OPTIONS' or path in API_AUTH_EXEMPT_PATHS:
            return None, False

        owner = owner_from_token(request.headers.get('x-user-token'))
        identity = f'owner:{owner}' if owner else f'ip:{_get_client_ip(request)}'
        is_chat = request.method == 'POST' and (
            path in _CHAT_ENDPOINTS or (path.startswith('/director/sessions/') and path.endswith('/regenerate'))
        )
        group = 'chat' if is_chat else 'default'
        # Anonymous chat requests still receive IP throttling and route authentication.
        # They cannot run a model or reserve another browser's generation capacity.
        needs_slot = is_chat and owner is not None
        global_group = 'chat' if needs_slot else 'default'
        now = monotonic()
        window = API_RATE_LIMIT_WINDOW_SECONDS
        while client_buckets and next(iter(client_buckets.values()))[-1] <= now - window:
            client_buckets.popitem(last=False)
        key = (identity, group)
        bucket = client_buckets.get(key)
        if bucket is None:
            bucket = deque()
        total = global_buckets[global_group]
        retry = _retry_after(bucket, now, window, client_limits[group])
        total_retry = _retry_after(total, now, window, global_limits[global_group])
        limit_scope = 'client'
        if total_retry > retry:
            retry, limit_scope = total_retry, 'global_rate'
        if not retry and needs_slot and active_chats >= max_active_chats:
            retry, limit_scope = 1, 'global_concurrency'
        if retry:
            logger.warning(
                'API rate limited path=%s bucket=%s limit_scope=%s client_key=%s window_seconds=%s retry_after=%s',
                path, group, limit_scope, hashlib.sha256(identity.encode()).hexdigest()[:12], window, retry,
            )
            return JSONResponse(
                status_code=429,
                content={'detail': f'Rate limit exceeded for {path}. Please retry later.',
                         'retry_after': retry, 'limit_scope': limit_scope},
                headers={'Retry-After': str(retry), 'Cache-Control': 'no-store'},
            ), False

        bucket.append(now)
        client_buckets[key] = bucket
        client_buckets.move_to_end(key)
        total.append(now)
        if needs_slot:
            active_chats += 1
        return None, needs_slot

    class APIProtectionMiddleware:
        """Pure ASGI: a disconnected upload may finish without a response.

        Do not buffer streams or turn cancellation into an HTTP success/error.
        The receive wrapper observes disconnects without consuming extra events.
        """

        def __init__(self, app):
            self.app = app

        async def __call__(self, scope, receive, send):
            nonlocal active_chats
            if scope['type'] != 'http':
                return await self.app(scope, receive, send)
            request = Request(scope)
            if _requires_api_key(request):
                provided_key = request.headers.get("x-api-key", "").strip()
                if not hmac.compare_digest(provided_key.encode(), API_ACCESS_KEY.encode()):
                    response = JSONResponse(status_code=401, content={"detail": "Invalid or missing API key."})
                    return await response(scope, receive, send)
            limited, holds_chat_slot = admit(request)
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
                if holds_chat_slot:
                    active_chats -= 1
                if not completed and (disconnected or cancelled):
                    logger.info(
                        "HTTP request cancelled request_id=%s method=%s path=%s reason=%s response_started=%s elapsed_ms=%s",
                        request_id, scope['method'], scope['path'],
                        'client_disconnect' if disconnected else 'task_cancelled', response_started,
                        round((monotonic() - started) * 1000),
                    )

    app.add_middleware(APIProtectionMiddleware)
