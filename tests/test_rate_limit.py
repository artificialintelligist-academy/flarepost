"""Each user's client keeps to a pace for tools/call, counted in Redis for every replica."""

import json
import os
from uuid import uuid4

import pytest
from mcp.server.auth.provider import AccessToken
from redis.asyncio import Redis

from flarepost import ratelimit
from flarepost.audit import MESSAGE_KEY, TOKEN_KEY
from flarepost.ratelimit import RateLimit, TokenBucket

pytestmark = pytest.mark.anyio

COPILOT = AccessToken(token="t", client_id="flarepost-copilot", scopes=["incidents:read"], subject="user-123")


class FakeBucket:
    """Answers every take with the same wait, and remembers whose bucket it was."""

    def __init__(self, wait: float | None = None):
        self.wait = wait
        self.taken: list[str] = []

    async def take(self, who: str) -> float | None:
        self.taken.append(who)
        return self.wait


async def reached(scope, receive, send):
    await send({"type": "http.response.start", "status": 200, "headers": []})
    await send({"type": "http.response.body", "body": b"reached"})


async def request(layer, token: AccessToken | None = COPILOT, method: str = "tools/call", audited: bool = True):
    """Send one request through the layer and return what it answered: status, headers and body."""
    scope = {"type": "http", "method": "POST", "path": "/mcp", "headers": []}
    if audited:
        scope[TOKEN_KEY] = token
        scope[MESSAGE_KEY] = {"jsonrpc": "2.0", "id": 1, "method": method, "params": {"name": "list_incidents"}}
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    await layer(scope, receive, send)
    start = next(message for message in sent if message["type"] == "http.response.start")
    body = b"".join(message.get("body", b"") for message in sent if message["type"] == "http.response.body")
    return start["status"], dict(start["headers"]), body


async def test_a_tool_call_within_the_pace_reaches_the_server():
    status, _, body = await request(RateLimit(reached, FakeBucket()))

    assert status == 200
    assert body == b"reached"


async def test_over_the_pace_the_client_gets_429_and_when_to_try_again():
    status, headers, body = await request(RateLimit(reached, FakeBucket(wait=2.3)))

    assert status == 429
    assert headers[b"retry-after"] == b"3"
    assert json.loads(body)["error"] == "rate_limited"


async def test_only_tool_calls_are_counted():
    bucket = FakeBucket(wait=5)

    status, _, _ = await request(RateLimit(reached, bucket), method="tools/list")

    assert status == 200
    assert bucket.taken == []


async def test_without_a_valid_token_the_sdk_answers_and_nothing_is_counted():
    bucket = FakeBucket(wait=5)

    status, _, _ = await request(RateLimit(reached, bucket), token=None)

    assert status == 200
    assert bucket.taken == []


async def test_each_user_and_client_has_its_own_bucket():
    bucket = FakeBucket()

    await request(RateLimit(reached, bucket))

    assert bucket.taken == ["flarepost-copilot|user-123"]


async def test_the_limit_refuses_to_run_without_the_audit_layer():
    with pytest.raises(RuntimeError, match="inside AuditLog"):
        await request(RateLimit(reached, FakeBucket()), audited=False)


async def test_when_redis_cannot_be_reached_calls_go_through():
    nobody_listens = Redis.from_url("redis://127.0.0.1:1/0", decode_responses=True)
    bucket = TokenBucket(nobody_listens, per_minute=60, burst=1)

    assert await bucket.take("anyone") is None
    await nobody_listens.aclose()


def test_the_pace_must_be_above_zero(monkeypatch):
    monkeypatch.setenv(ratelimit.BURST_ENV, "0")

    with pytest.raises(RuntimeError, match=ratelimit.BURST_ENV):
        ratelimit.from_environment("redis://127.0.0.1:6379/0")


@pytest.fixture
async def redis():
    url = os.environ.get("FLAREPOST_TEST_REDIS")
    if not url:
        pytest.skip("set FLAREPOST_TEST_REDIS to run against a real Redis")
    client = Redis.from_url(url, decode_responses=True)
    yield client
    await client.aclose()


async def test_a_client_may_call_in_a_burst_then_has_to_wait(redis):
    bucket = TokenBucket(redis, per_minute=60, burst=3)
    who = f"test-{uuid4()}"

    waits = [await bucket.take(who) for _ in range(4)]

    assert waits[:3] == [None, None, None]
    assert 0 < waits[3] <= 1


async def test_one_client_spending_its_bucket_leaves_the_others_alone(redis):
    bucket = TokenBucket(redis, per_minute=60, burst=1)
    first, second = f"test-{uuid4()}", f"test-{uuid4()}"

    assert await bucket.take(first) is None
    assert await bucket.take(first) is not None
    assert await bucket.take(second) is None