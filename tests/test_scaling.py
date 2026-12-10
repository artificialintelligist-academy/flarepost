"""Running several instances: shared requestState keys, and events that travel through Redis."""

import socket

import anyio
import pytest
from mcp.server.mcpserver import RequestStateSecurity
from mcp.server.subscriptions import ResourceUpdated, ToolsListChanged
from redis.asyncio import Redis
from redis.asyncio.retry import Retry
from redis.backoff import NoBackoff

from flarepost import events
from flarepost.events import RedisSubscriptionBus, decode, encode
from flarepost.server import request_state_security, subscription_bus


def unreachable_bus() -> RedisSubscriptionBus:
    """A bus pointing at a port nobody listens on, failing at once instead of after redis-py's own retries."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    url = f"redis://127.0.0.1:{port}/0"
    bus = RedisSubscriptionBus(url)
    bus._redis = Redis.from_url(url, decode_responses=True, retry=Retry(NoBackoff(), 0))
    return bus


def test_without_a_key_each_instance_makes_its_own(monkeypatch):
    monkeypatch.delenv("FLAREPOST_REQUEST_STATE_KEY", raising=False)

    assert request_state_security() is None


def test_with_a_key_every_instance_seals_with_it(monkeypatch):
    monkeypatch.setenv("FLAREPOST_REQUEST_STATE_KEY", "a" * 64)

    assert isinstance(request_state_security(), RequestStateSecurity)


def test_a_resource_update_survives_the_trip_through_redis():
    event = ResourceUpdated(uri="flarepost://incidents/2/timeline")

    assert decode(encode(event)) == event


def test_a_list_change_survives_the_trip_through_redis():
    assert decode(encode(ToolsListChanged())) == ToolsListChanged()


def test_without_redis_the_sdk_keeps_events_in_memory(monkeypatch):
    monkeypatch.delenv("FLAREPOST_REDIS_URL", raising=False)

    assert subscription_bus() is None


@pytest.mark.anyio
async def test_without_redis_the_relay_keeps_trying_instead_of_stopping_the_server(monkeypatch, caplog):
    monkeypatch.setattr(events, "FIRST_RETRY_SECONDS", 0.01)
    bus = unreachable_bus()

    with anyio.move_on_after(1):
        await bus.relay()

    assert caplog.text.count("connecting again") >= 2


@pytest.mark.anyio
async def test_without_redis_an_event_is_dropped_and_the_tool_call_goes_on(caplog):
    bus = unreachable_bus()

    await bus.publish(ResourceUpdated(uri="flarepost://incidents/1"))

    assert "Dropped a subscription event" in caplog.text