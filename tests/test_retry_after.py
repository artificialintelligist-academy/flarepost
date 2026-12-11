"""A client that hears 429 waits as long as Flarepost asks, tries once more, and only for a short wait."""

from datetime import UTC, datetime, timedelta
from email.utils import format_datetime

import httpx2
import pytest

from flarepost import remote
from flarepost.remote import RespectRetryAfter, retry_after

pytestmark = pytest.mark.anyio

BODY = b'{"jsonrpc": "2.0", "id": 1, "method": "tools/call"}'


def server(*answers: tuple[int, dict]):
    """A server that gives these answers in order and remembers every body it received."""
    received: list[bytes] = []

    def handle(request: httpx2.Request) -> httpx2.Response:
        received.append(request.content)
        status, headers = answers[len(received) - 1]
        return httpx2.Response(status, headers=headers, json={})

    return httpx2.MockTransport(handle), received


@pytest.fixture
def waits(monkeypatch) -> list[float]:
    """Record every wait instead of sleeping through it."""
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    monkeypatch.setattr(remote.anyio, "sleep", sleep)
    return slept


async def post(transport: httpx2.AsyncBaseTransport) -> httpx2.Response:
    async with httpx2.AsyncClient(transport=RespectRetryAfter(transport)) as http:
        return await http.post("http://127.0.0.1:8000/mcp", content=BODY)


async def test_a_429_is_sent_again_after_the_wait_the_server_asks(waits):
    transport, received = server((429, {"retry-after": "2"}), (200, {}))

    response = await post(transport)

    assert response.status_code == 200
    assert received == [BODY, BODY]
    assert waits == [2.0]


async def test_it_tries_once_more_and_no_more(waits):
    transport, received = server((429, {"retry-after": "1"}), (429, {"retry-after": "1"}))

    response = await post(transport)

    assert response.status_code == 429
    assert len(received) == 2


async def test_a_long_wait_is_left_to_the_caller(waits):
    transport, received = server((429, {"retry-after": "60"}))

    response = await post(transport)

    assert response.status_code == 429
    assert len(received) == 1
    assert waits == []


async def test_without_retry_after_nothing_is_sent_again(waits):
    transport, received = server((429, {}))

    response = await post(transport)

    assert response.status_code == 429
    assert len(received) == 1


async def test_other_errors_are_never_sent_again(waits):
    transport, received = server((500, {}))

    response = await post(transport)

    assert response.status_code == 500
    assert len(received) == 1


def test_retry_after_may_be_an_http_date():
    in_three_seconds = format_datetime(datetime.now(UTC) + timedelta(seconds=3), usegmt=True)

    assert 1 < retry_after(in_three_seconds) <= 3