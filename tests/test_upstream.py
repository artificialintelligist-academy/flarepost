"""Bugs in our dependencies that Flarepost lives with, each marked so CI notices when it is fixed.

A strict xfail fails today, as expected. When a new version fixes the bug the
test passes, and strict turns that into a failure, so we drop the mark instead
of carrying a workaround nobody remembers.
"""

import pytest
from mcp import Client, MCPError
from mcp_types import INVALID_PARAMS

pytestmark = pytest.mark.anyio


@pytest.mark.xfail(
    strict=True,
    reason=(
        "MCP Python SDK 2.3.0 answers prompts/get for an unknown prompt with -32603 Internal error. "
        "The spec says servers SHOULD answer -32602 Invalid params. "
        "Open fix: https://github.com/modelcontextprotocol/python-sdk/pull/1872"
    ),
)
async def test_an_unknown_prompt_is_invalid_params(client: Client):
    with pytest.raises(MCPError) as refused:
        await client.get_prompt("no_such_prompt")

    assert refused.value.error.code == INVALID_PARAMS