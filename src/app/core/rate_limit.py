"""Shared fixed windows, counted once when a request enters an API operation."""

import asyncio
import hashlib
from math import ceil
from uuid import UUID

import structlog
from fastapi import HTTPException, Request
from redis.exceptions import RedisError

log = structlog.get_logger()

# (burst, window in seconds). Keys use route templates, never caller-supplied IDs.
ACTOR_LIMITS = {
    "/api/riders/{id}/location": (60, 10),
    "/api/riders/{id}/offers": (150, 10),
    "/api/orders/{id}/track": (30, 10),
    "/api/support/ask": (12, 60),
}
PUBLIC_LIMITS = {
    "/api/eval/actors": (30, 10),
    "/api/payments/webhook": (600, 10),
}

# Expire on first use. A rejected burst cannot push the deadline back.
_CONSUME = """
local n = redis.call('INCR', KEYS[1])
if n == 1 then redis.call('PEXPIRE', KEYS[1], ARGV[2]) end
if n <= tonumber(ARGV[1]) then return 0 end
return math.max(1, redis.call('PTTL', KEYS[1]))
"""


async def enforce_limit(request: Request, actor: UUID | None = None) -> None:
    state = request.app.state
    if not state.settings.enable_rate_limiting:
        return
    path = request.scope["route"].path
    if actor is None:
        host = request.client.host if request.client else "unknown"
        identity = "ip:" + hashlib.sha256(host.encode()).hexdigest()
        limit, window = PUBLIC_LIMITS.get(path, (30, 10))
    else:
        identity = f"actor:{actor}"
        limit, window = ACTOR_LIMITS.get(path, (120, 10))
    key = f"tomato:limit:{identity}:{request.method}:{path}"
    try:
        async with asyncio.timeout(2):
            remaining = await state.redis.eval(_CONSUME, 1, key, limit, window * 1000)
    except (RedisError, TimeoutError) as exc:
        # Throttling is optional. Preserve the underlying operation's own
        # availability and safety policy, especially for payment retries.
        log.warning("rate_limit_unavailable", error_type=type(exc).__name__)
        return
    if remaining:
        raise HTTPException(429, headers={"Retry-After": str(ceil(remaining / 1000))})
