import asyncio
from contextlib import asynccontextmanager
from uuid import UUID

import structlog
from redis.asyncio import Redis
from redis.exceptions import RedisError

from app.core.errors import DomainError
from app.modules.riders.schemas import RiderLocation

log = structlog.get_logger()
GEO_KEY = "tomato:riders:geo"
PRESENCE_SECONDS = 60


def location_key(rider_id: UUID) -> str:
    return f"tomato:riders:location:{rider_id}"


# Compare receipt times inside Redis, before changing either key. Absolute expiry
# charges any time spent waiting for authentication or a Redis connection.
_UPDATE = """
local previous = redis.call('HGET', KEYS[2], 'received_us')
local received = tonumber(ARGV[4])
if previous and tonumber(previous) >= received then return 0 end

local now = redis.call('TIME')
local now_ms = now[1] * 1000 + math.floor(now[2] / 1000)
local expires = math.min(math.floor(received / 1000), now_ms) + ARGV[5] * 1000
if expires <= now_ms then return 0 end

redis.call('GEOADD', KEYS[1], ARGV[2], ARGV[3], ARGV[1])
redis.call('HSET', KEYS[2], 'lng', ARGV[2], 'lat', ARGV[3], 'received_us', ARGV[4])
redis.call('PEXPIREAT', KEYS[2], expires)
-- Publish only a wake-up on this rider's channel. Never broadcast coordinates.
redis.call('PUBLISH', KEYS[2], 'changed')
return 1
"""

# Recheck after the database read. An intervening ping can move the member
# outside the radius or refresh a previously expired record.
_CHECK = """
local now = redis.call('TIME')
local cutoff = now[1] * 1000000 + now[2] - ARGV[1] * 1000000
local live = {}
for i = 1, #KEYS - 1 do
    local key = KEYS[i + 1]
    local member, score = ARGV[2*i], ARGV[2*i + 1]
    local received = tonumber(redis.call('HGET', key, 'received_us'))
    if not received or received <= cutoff or redis.call('PTTL', key) < 0 then
        if ARGV[#ARGV] == 'prune' then redis.call('ZREM', KEYS[1], member) end
    elseif tonumber(redis.call('ZSCORE', KEYS[1], member)) == tonumber(score) then
        table.insert(live, i)
    end
end
return live
"""


@asynccontextmanager
async def redis_operation(timeout: float = 2):
    try:
        async with asyncio.timeout(timeout):
            yield
    except (RedisError, TimeoutError) as exc:
        log.warning("rider_presence_unavailable", error_type=type(exc).__name__)
        raise DomainError(
            503,
            "RIDER_PRESENCE_UNAVAILABLE",
            "Rider locations unavailable. Retry shortly.",
        ) from None


async def update_location(
    redis: Redis, rider_id: UUID, point: RiderLocation, received_us: int
) -> bool:
    async with redis_operation():
        return bool(
            await redis.eval(
                _UPDATE,
                2,
                GEO_KEY,
                location_key(rider_id),
                str(rider_id),
                point.lng,
                point.lat,
                received_us,
                PRESENCE_SECONDS,
            )
        )


async def fresh_members(
    redis: Redis, scores: dict[UUID, int], *, prune: bool = True
) -> set[UUID]:
    """Check live positions. Read-only callers can disable stale GEO cleanup."""
    members = list(scores)
    keys = [location_key(rider_id) for rider_id in members]
    args = [
        part for rider_id, score in scores.items() for part in (str(rider_id), score)
    ]
    async with redis_operation():
        live = await redis.eval(
            _CHECK,
            1 + len(keys),
            GEO_KEY,
            *keys,
            PRESENCE_SECONDS,
            *args,
            "prune" if prune else "read",
        )
    return {members[index - 1] for index in live}


async def current_location(redis: Redis, rider_id: UUID) -> RiderLocation | None:
    """Read coordinates, server time and presence in one Redis transaction."""
    key = location_key(rider_id)
    async with redis_operation(timeout=0.25), redis.pipeline(transaction=True) as pipe:
        pipe.hmget(key, "received_us", "lat", "lng")
        pipe.pttl(key)
        pipe.zscore(GEO_KEY, str(rider_id))
        pipe.time()
        (received, lat, lng), ttl, score, (seconds, micros) = await pipe.execute()
    if None in (received, lat, lng, score) or ttl <= 0:
        return None
    try:
        if seconds * 1_000_000 + micros - int(received) >= PRESENCE_SECONDS * 1_000_000:
            return None
        return RiderLocation(lat=float(lat), lng=float(lng))
    except (ValueError, OverflowError):
        log.warning("invalid_rider_presence")
        return None


async def is_online(redis: Redis, rider_id: UUID) -> bool:
    return await current_location(redis, rider_id) is not None
