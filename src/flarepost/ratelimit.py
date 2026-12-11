"""Limit how fast each user's client may call tools, across every Flarepost replica.

The spec says servers MUST rate limit tool invocations. Each pair of user and
client gets a token bucket in Redis: it holds up to `burst` calls and refills
at `per_minute`, so an agent may call a few tools in a row and then has to keep
to the average. The bucket lives in Redis and not in memory, because with three
replicas a counter in each process would let every client go three times as
fast. A Lua script reads, decides and writes in one atomic step, with Redis's
own clock, so two replicas never race and their clocks never disagree.

Over the limit the client gets HTTP 429 with Retry-After. If Redis cannot be
reached the call goes through: the limit protects capacity, while
authentication and scopes keep failing closed.
"""

import json
import logging
import math
import os

from redis.asyncio import Redis

from flarepost.audit import MESSAGE_KEY, TOKEN_KEY, respond
from flarepost.events import UNREACHABLE

logger = logging.getLogger(__name__)

PER_MINUTE_ENV = "FLAREPOST_RATE_LIMIT_PER_MINUTE"
BURST_ENV = "FLAREPOST_RATE_LIMIT_BURST"
# The Game Day polls two tools every two seconds, about 60 calls a minute, so
# the default leaves it room. An agent calls a few tools in a row, then waits
# for the model, which the burst allows.
DEFAULT_PER_MINUTE = 120
DEFAULT_BURST = 30
KEY_PREFIX = "flarepost:rate-limit:"

# KEYS[1] is the bucket; ARGV[1] its capacity; ARGV[2] the calls it regains per second.
# It returns whether the call may go on, and if not, the seconds until it may.
TAKE = """
local capacity = tonumber(ARGV[1])
local rate = tonumber(ARGV[2])
local clock = redis.call('TIME')
local now = tonumber(clock[1]) + tonumber(clock[2]) / 1000000
local state = redis.call('HMGET', KEYS[1], 'tokens', 'at')
local tokens = tonumber(state[1]) or capacity
local at = tonumber(state[2]) or now
tokens = math.min(capacity, tokens + (now - at) * rate)
local allowed, wait = 0, 0
if tokens >= 1 then
  tokens = tokens - 1
  allowed = 1
else
  wait = (1 - tokens) / rate
end
redis.call('HSET', KEYS[1], 'tokens', tokens, 'at', now)
-- A bucket left alone refills completely; after that it can go.
redis.call('EXPIRE', KEYS[1], math.ceil(capacity / rate) + 1)
return {allowed, tostring(wait)}
"""


class TokenBucket:
    """One bucket per key in Redis, shared by every replica."""

    def __init__(self, redis: Redis, per_minute: int, burst: int):
        self.capacity = burst
        self.rate = per_minute / 60
        self._take = redis.register_script(TAKE)

    async def take(self, who: str) -> float | None:
        """Spend one call from this bucket. None if it may go on, else the seconds to wait."""
        try:
            allowed, wait = await self._take(keys=[KEY_PREFIX + who], args=[self.capacity, self.rate])
        except UNREACHABLE as error:
            logger.warning("Rate limit not applied, Redis is unreachable: %s", type(error).__name__)
            return None
        return None if int(allowed) else float(wait)


class RateLimit:
    """Answer 429 to a tools/call whose user and client have used up their bucket.

    It runs inside the audit layer, which has verified the token and read the
    message, so the 429 is recorded like any other refusal. Requests without a
    valid token go on to the SDK, which answers 401.
    """

    def __init__(self, app, bucket: TokenBucket):
        self.app = app
        self.bucket = bucket

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if TOKEN_KEY not in scope or MESSAGE_KEY not in scope:
            raise RuntimeError("RateLimit must run inside AuditLog, which reads the token and the body.")
        token, message = scope[TOKEN_KEY], scope[MESSAGE_KEY]
        if token is None or message is None or message.get("method") != "tools/call":
            await self.app(scope, receive, send)
            return
        wait = await self.bucket.take(f"{token.client_id}|{token.subject}")
        if wait is None:
            await self.app(scope, receive, send)
            return
        retry = max(1, math.ceil(wait))
        body = json.dumps({
            "error": "rate_limited",
            "error_description": f"Too many tool calls. Try again in {retry} s.",
        }).encode()
        await respond(send, 429, body, [(b"retry-after", str(retry).encode())])


def from_environment(url: str) -> TokenBucket:
    """A bucket in the Redis at this URL, with the pace set in the environment or the defaults."""
    per_minute = _positive(PER_MINUTE_ENV, DEFAULT_PER_MINUTE)
    burst = _positive(BURST_ENV, DEFAULT_BURST)
    return TokenBucket(Redis.from_url(url, decode_responses=True), per_minute, burst)


def _positive(name: str, default: int) -> int:
    value = int(os.environ.get(name, default))
    if value < 1:
        raise RuntimeError(f"{name} must be a whole number above 0.")
    return value