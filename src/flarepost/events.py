"""Share subscription events between Flarepost instances through Redis pub/sub."""

import dataclasses
import json
import logging
from collections.abc import Callable

import anyio
from mcp.server.subscriptions import (
    InMemorySubscriptionBus,
    PromptsListChanged,
    ResourcesListChanged,
    ResourceUpdated,
    ServerEvent,
    ToolsListChanged,
)
from redis.asyncio import Redis
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

logger = logging.getLogger(__name__)

CHANNEL = "flarepost:events"
EVENT_TYPES = {
    cls.__name__: cls
    for cls in (ResourceUpdated, ResourcesListChanged, ToolsListChanged, PromptsListChanged)
}
# An orchestrator starts every piece at once, so Redis may come up after
# Flarepost, or restart while it runs. The relay waits and connects again,
# doubling the wait each time up to the maximum, so notifications come back
# within seconds of Redis.
FIRST_RETRY_SECONDS = 1.0
MAX_RETRY_SECONDS = 10.0
UNREACHABLE = (RedisConnectionError, RedisTimeoutError)


def encode(event: ServerEvent) -> str:
    """Turn an event into JSON so it can travel through Redis."""
    return json.dumps({"type": type(event).__name__, **dataclasses.asdict(event)})


def decode(message: str) -> ServerEvent:
    """Turn JSON from Redis back into the event the SDK expects."""
    data = json.loads(message)
    return EVENT_TYPES[data.pop("type")](**data)


class RedisSubscriptionBus:
    """A SubscriptionBus for several instances: every event goes through Redis to all of them.

    Each instance relays what arrives from Redis to its own in-memory bus,
    which delivers it to the listen streams open in that process. Redis being
    away never stops the server: notifications pause and come back with it.
    """

    def __init__(self, url: str):
        self._redis = Redis.from_url(url, decode_responses=True)
        self._local = InMemorySubscriptionBus()

    async def publish(self, event: ServerEvent) -> None:
        """Send the event to every instance, or drop it if Redis is unreachable.

        The change behind the event is already saved, so the tool call must not
        fail: a missed notification only means a client sees the change later.
        """
        try:
            await self._redis.publish(CHANNEL, encode(event))
        except UNREACHABLE as error:
            logger.warning("Dropped a subscription event, Redis is unreachable: %s", type(error).__name__)

    def subscribe(self, listener: Callable[[ServerEvent], None]) -> Callable[[], None]:
        return self._local.subscribe(listener)

    async def relay(self) -> None:
        """Run while the instance lives, passing every event from Redis to local listeners.

        If Redis cannot be reached, wait and connect again, and say so when it
        works: a silent recovery looks exactly like a relay that is still down.
        Events published while this instance was disconnected are not replayed.
        """
        delay = FIRST_RETRY_SECONDS
        while True:
            pubsub = self._redis.pubsub()
            try:
                await pubsub.subscribe(CHANNEL)
                logger.info("Relaying subscription events through Redis")
                delay = FIRST_RETRY_SECONDS
                async for message in pubsub.listen():
                    if message["type"] == "message":
                        await self._local.publish(decode(message["data"]))
            except UNREACHABLE as error:
                logger.warning("Redis is unreachable (%s), connecting again in %.0f s", type(error).__name__, delay)
            finally:
                await pubsub.aclose()
            await anyio.sleep(delay)
            delay = min(delay * 2, MAX_RETRY_SECONDS)