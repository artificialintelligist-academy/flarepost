"""Connect to Flarepost as an MCP client: show what it offers, or answer a question with an LLM."""

import argparse
import logging
import os
import sys
from contextlib import AbstractAsyncContextManager, AsyncExitStack

import anyio
from anthropic import AsyncAnthropic
from mcp import Client, MCPError, StdioServerParameters
from mcp.types import TextResourceContents
from opentelemetry import trace

from flarepost import telemetry
from flarepost.copilot.agent import GITHUB_NOTE, SYSTEM, Attach, ask, toolbox
from flarepost.copilot.elicitation import ask_in_terminal
from flarepost.remote import remote

# Over stdio the server only inherits a minimal allow-list of variables,
# so anything Flarepost needs has to be passed on explicitly. The Anthropic
# key is not on the list: only the copilot talks to the LLM. The OTLP endpoint
# is, so a server started over stdio sends its spans to the same backend.
PASSTHROUGH_ENV = ("FLAREPOST_DB", "FLAREPOST_SLACK_WEBHOOK_URL", telemetry.ENDPOINT_ENV)
# Set it to a running server's endpoint, e.g. http://127.0.0.1:8000/mcp.
FLAREPOST_URL_ENV = "FLAREPOST_URL"

GITHUB_TOKEN_ENV = "GITHUB_PERSONAL_ACCESS_TOKEN"
GITHUB_OWNER = os.environ.get("FLAREPOST_GITHUB_OWNER", "artificialintelligist-academy")
# A fixed version, so a new release cannot rename the tools the course relies on.
GITHUB_IMAGE = "ghcr.io/github/github-mcp-server:v2.2.0"

RUNBOOK_URI = "flarepost://runbooks/{service}"

AGENT_NAME = "flarepost-copilot"
TRACER = trace.get_tracer("flarepost.copilot")


def server_parameters() -> StdioServerParameters:
    """Launch Flarepost with the same Python, passing on the variables it needs."""
    env = {name: os.environ[name] for name in PASSTHROUGH_ENV if name in os.environ}
    return StdioServerParameters(command=sys.executable, args=["-m", "flarepost"], env=env)


def flarepost_server() -> AbstractAsyncContextManager | StdioServerParameters:
    """Use a running Flarepost over Streamable HTTP if FLAREPOST_URL is set, else start one over stdio.

    Over HTTP the connection logs in with OAuth when the server asks for it,
    or sends FLAREPOST_TOKEN instead if it is set.
    """
    url = os.environ.get(FLAREPOST_URL_ENV)
    return remote(url) if url else server_parameters()


def github_parameters() -> StdioServerParameters | None:
    """Run GitHub's official MCP server in Docker, read-only and limited to repos and pull requests."""
    token = os.environ.get(GITHUB_TOKEN_ENV)
    if not token:
        return None
    return StdioServerParameters(
        command="docker",
        args=[
            "run", "-i", "--rm",
            "-e", GITHUB_TOKEN_ENV,
            "-e", "GITHUB_READ_ONLY=1",
            "-e", "GITHUB_TOOLSETS=repos,pull_requests",
            GITHUB_IMAGE,
            # Its logs go to a file inside the container, which --rm throws away.
            "stdio", "--log-file=/tmp/github-mcp-server.log",
        ],
        env={GITHUB_TOKEN_ENV: token},
    )


async def describe(client: Client) -> str:
    """A short report of the server, what it offers and its open incidents."""
    tools = await client.list_tools()
    resources = await client.list_resources()
    templates = await client.list_resource_templates()
    prompts = await client.list_prompts()
    page = (await client.call_tool("list_incidents", {"status": "open"})).structured_content

    lines = [
        f"Connected to {client.server_info.name} using protocol {client.protocol_version}",
        "",
        "Tools:      " + ", ".join(tool.name for tool in tools.tools),
        "Resources:  " + ", ".join(str(resource.uri) for resource in resources.resources),
        "Templates:  " + ", ".join(t.uri_template for t in templates.resource_templates),
        "Prompts:    " + ", ".join(prompt.name for prompt in prompts.prompts),
        "",
        "Open incidents:",
    ]
    for incident in page["incidents"]:
        lines.append(
            f"  #{incident['id']} [{incident['severity']}] {incident['title']} ({incident['service']})"
        )
    if not page["incidents"]:
        lines.append("  none")
    return "\n".join(lines)


def runbook_attacher(flarepost: Client) -> Attach:
    """Attach the runbook of each incident the model looks up, as a user attaches it in Claude Desktop.

    Resources are controlled by the application: here the copilot decides what
    the model reads, once per runbook. Services without a runbook get nothing.
    """
    attached: set[str] = set()

    async def attach(tool_name: str, structured: dict) -> list[str]:
        if tool_name != "flarepost_get_incident":
            return []
        uri = RUNBOOK_URI.format(service=structured["service"])
        if uri in attached:
            return []
        attached.add(uri)
        try:
            result = await flarepost.read_resource(uri)
        except MCPError:
            return []
        text = "\n".join(
            content.text for content in result.contents if isinstance(content, TextResourceContents)
        )
        return [f"Runbook for {structured['service']}, attached by the copilot from {uri}:\n\n{text}"]

    return attach


async def run(question: str | None) -> None:
    """One trace per run, named as the OpenTelemetry GenAI conventions name an agent invocation.

    The span is opened before the clients connect, so every MCP request they
    send, to Flarepost or to GitHub, becomes its child and carries it in _meta.
    """
    with TRACER.start_as_current_span(
        f"invoke_agent {AGENT_NAME}",
        attributes={"gen_ai.operation.name": "invoke_agent", "gen_ai.agent.name": AGENT_NAME},
    ):
        await _answer(question)


async def _answer(question: str | None) -> None:
    async with AsyncExitStack() as stack:
        flarepost = await stack.enter_async_context(
            Client(flarepost_server(), elicitation_callback=ask_in_terminal)
        )
        if question is None:
            print(await describe(flarepost))
            return

        clients = {"flarepost": flarepost}
        system = SYSTEM
        github = github_parameters()
        if github is None:
            print(f"(GitHub is not connected: set {GITHUB_TOKEN_ENV} in .env to use it.)")
        else:
            clients["github"] = await stack.enter_async_context(Client(github))
            system += "\n\n" + GITHUB_NOTE.format(owner=GITHUB_OWNER)
        box = await toolbox(clients)
        print(await ask(box, AsyncAnthropic(), question, system=system, attach=runbook_attacher(flarepost)))


def main() -> None:
    # Importing Flarepost sets up the SDK's logging at INFO, and the Anthropic SDK
    # logs every HTTP request through the httpx2 logger. Keep only warnings.
    logging.getLogger("httpx2").setLevel(logging.WARNING)
    telemetry.configure(AGENT_NAME)
    parser = argparse.ArgumentParser(description="The Flarepost on-call copilot.")
    parser.add_argument("question", nargs="?", help="a question for the copilot; omit it for a report")
    args = parser.parse_args()
    try:
        anyio.run(run, args.question)
    except KeyboardInterrupt:
        # Ctrl+C is how a user stops the copilot, not an error.
        print("\nStopped.")