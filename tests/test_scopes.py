"""Every tool declares the scope a token needs to call it, in the same place it is registered."""

import pytest
from mcp import Client

from flarepost import server
from flarepost.scopes import INCIDENTS_READ, INCIDENTS_WRITE, SLACK_POST


def tools_needing(scope: str) -> set[str]:
    return {name for name, needed in server.TOOL_SCOPES.items() if needed == scope}


@pytest.mark.anyio
async def test_every_tool_the_server_lists_declares_a_scope(client: Client):
    listed = {tool.name for tool in (await client.list_tools()).tools}

    assert listed == set(server.TOOL_SCOPES)


def test_reading_needs_only_the_base_scope():
    # The board refreshes itself through get_incident_board, so it needs only reading too.
    assert tools_needing(INCIDENTS_READ) == {
        "get_incident",
        "list_incidents",
        "get_timeline",
        "show_incident_board",
        "get_incident_board",
    }


def test_changing_incidents_needs_incidents_write():
    assert tools_needing(INCIDENTS_WRITE) == {"create_incident", "update_incident", "resolve_incident", "add_note"}


def test_everything_that_ends_up_in_slack_needs_slack_post():
    assert tools_needing(SLACK_POST) == {
        "post_to_slack",
        "post_incident_digest",
        "draft_status_update",
        "revise_status_update",
        "publish_status_update",
        "discard_status_update",
    }