"""The copilot asks the server's questions at the terminal, starting from the answer the server proposes."""

import pytest
from mcp import Client

from flarepost.copilot.elicitation import ask_in_terminal
from flarepost.server import mcp

pytestmark = pytest.mark.anyio

DISK = {"title": "Disk usage at 85% on the logs volume", "service": "logging", "severity": "sev4"}
PROPOSED = "Deleted old log archives on the logs volume. Disk usage is back to 40%."


@pytest.fixture
def terminal(monkeypatch) -> tuple[list[str], list[str]]:
    """A person at the terminal: they type the answers in typed, and every prompt they saw ends up in shown."""
    typed: list[str] = []
    shown: list[str] = []

    def fake_input(prompt: str = "") -> str:
        shown.append(prompt)
        return typed.pop(0)

    monkeypatch.setattr("builtins.input", fake_input)
    return typed, shown


@pytest.fixture
async def copilot():
    async with Client(mcp, raise_exceptions=True, elicitation_callback=ask_in_terminal) as connected:
        yield connected


async def create(client: Client, incident: dict = DISK) -> int:
    return (await client.call_tool("create_incident", incident)).structured_content["id"]


async def test_the_prompt_shows_the_answer_the_server_proposes(copilot: Client, terminal):
    typed, shown = terminal
    typed.append("")

    await copilot.call_tool("resolve_incident", {"incident_id": await create(copilot), "summary": PROPOSED})

    assert f"Proposed: {PROPOSED}" in shown[0]


async def test_enter_keeps_the_proposed_answer(copilot: Client, terminal):
    typed, _ = terminal
    typed.append("")

    result = await copilot.call_tool("resolve_incident", {"incident_id": await create(copilot), "summary": PROPOSED})

    assert result.structured_content["resolved"] is True
    assert result.structured_content["resolution"] == PROPOSED


async def test_typing_replaces_the_proposed_answer(copilot: Client, terminal):
    typed, _ = terminal
    typed.append("Moved the log archives to object storage.")

    result = await copilot.call_tool("resolve_incident", {"incident_id": await create(copilot), "summary": PROPOSED})

    assert result.structured_content["resolution"] == "Moved the log archives to object storage."


async def test_enter_with_nothing_proposed_cancels(copilot: Client, terminal):
    typed, shown = terminal
    typed.append("")

    result = await copilot.call_tool("resolve_incident", {"incident_id": await create(copilot)})

    assert result.structured_content["resolved"] is False
    assert "Enter to skip" in shown[0]


async def test_a_yes_no_question_needs_a_yes(copilot: Client, terminal):
    typed, _ = terminal
    incident_id = await create(copilot)
    typed.append("n")

    result = await copilot.call_tool("update_incident", {"incident_id": incident_id, "severity": "sev1"})

    assert result.structured_content["updated"] is False