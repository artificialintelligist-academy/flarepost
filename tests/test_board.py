"""The incident board: the tool the model calls, the tool the board polls, and the page itself."""

from contextlib import closing

import pytest
from mcp import Client

from flarepost import storage
from flarepost.apps.board import BOARD_URI
from flarepost.domain import Severity

pytestmark = pytest.mark.anyio

APP_MIME_TYPE = "text/html;profile=mcp-app"


def open_incident(title: str, service: str, severity: Severity) -> int:
    with closing(storage.connect()) as conn:
        return storage.create_incident(conn, title, service, severity, "").id


@pytest.fixture
def incidents():
    """A sev3 opened first, then a sev1, then a sev2 that is already resolved."""
    sev3 = open_incident("Slow search results", "search-api", Severity.SEV3)
    sev1 = open_incident("Checkout returns 500", "checkout-api", Severity.SEV1)
    resolved = open_incident("Login emails delayed", "auth-service", Severity.SEV2)
    with closing(storage.connect()) as conn:
        storage.resolve_incident(conn, resolved, "The mail queue was drained.")
    return sev3, sev1, resolved


async def test_both_tools_point_at_the_board_and_only_one_is_for_the_model(client: Client):
    tools = {tool.name: tool for tool in (await client.list_tools()).tools}

    show = tools["show_incident_board"].meta["ui"]
    poll = tools["get_incident_board"].meta["ui"]
    assert show["resourceUri"] == BOARD_URI
    assert "visibility" not in show
    assert poll["resourceUri"] == BOARD_URI
    assert poll["visibility"] == ["app"]


async def test_the_board_is_served_as_an_mcp_app(client: Client):
    result = await client.read_resource(BOARD_URI)

    [page] = result.contents
    assert page.mime_type == APP_MIME_TYPE
    assert "<title>Flarepost incident board</title>" in page.text


async def test_a_client_without_apps_reads_the_same_incidents_as_text(client: Client, incidents):
    sev3, sev1, _ = incidents

    result = await client.call_tool("show_incident_board", {})

    text = result.content[0].text
    assert text.startswith("2 unresolved:")
    assert text.index(f"#{sev1} sev1") < text.index(f"#{sev3} sev3")
    assert "Login emails delayed" not in text


async def test_the_board_gets_the_unresolved_incidents_worst_first(client: Client, incidents):
    sev3, sev1, _ = incidents

    result = await client.call_tool("get_incident_board", {})

    assert [incident["id"] for incident in result.structured_content["incidents"]] == [sev1, sev3]


async def test_an_empty_board_says_so(client: Client):
    result = await client.call_tool("show_incident_board", {})

    assert result.content[0].text == "No incident is unresolved."