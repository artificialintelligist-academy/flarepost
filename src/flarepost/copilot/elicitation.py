"""Answer the server's elicitation requests by asking the person at the terminal."""

import anyio
from mcp.client import ClientRequestContext
from mcp.types import ElicitRequestParams, ElicitResult


async def ask_in_terminal(context: ClientRequestContext, params: ElicitRequestParams) -> ElicitResult:
    """Ask each field of the requested form, starting from the answer the server proposes, if any.

    Enter keeps the proposed answer. With nothing proposed, an empty answer
    cancels. Anything but yes to a yes/no question declines.
    """
    schema = getattr(params, "requested_schema", None)
    if not schema:
        return ElicitResult(action="decline")

    print(f"\n? {params.message}")
    content = {}
    for name, field in schema.get("properties", {}).items():
        is_bool = field.get("type") == "boolean"
        answer = (await anyio.to_thread.run_sync(input, _prompt(name, field))).strip()
        if answer:
            value = answer.lower() in ("y", "yes") if is_bool else answer
        elif "default" in field:
            value = field["default"]
        else:
            return ElicitResult(action="cancel")
        if is_bool and value is not True:
            return ElicitResult(action="decline")
        content[name] = value
    return ElicitResult(action="accept", content=content)


def _prompt(name: str, field: dict) -> str:
    """The question for one field, saying what Enter does."""
    label = field.get("description", name)
    if field.get("type") == "boolean":
        if "default" not in field:
            return f"  {label} [y/n, Enter to skip]\n  > "
        choices = "Y/n" if field["default"] is True else "y/N"
        return f"  {label} [{choices}]\n  > "
    if "default" not in field:
        return f"  {label} (Enter to skip)\n  > "
    return f"  {label}\n  Proposed: {field['default']}\n  Press Enter to keep it, or type a new answer.\n  > "