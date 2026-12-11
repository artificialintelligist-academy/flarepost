"""The incident board: an MCP App that shows the unresolved incidents and keeps itself up to date.

show_incident_board is the tool the model calls. Hosts that support MCP Apps
render board.html next to its result; every other host shows its text, which
says the same. The board then calls get_incident_board through the host every
few seconds. That tool is for the board only: the host keeps it from the model.

board.html is built from ui/ and is not kept in git. Build it with
"npm --prefix ui ci" and then "npm --prefix ui run build".
"""

from contextlib import closing
from dataclasses import dataclass
from importlib.resources import files

from mcp.server.apps import Apps, client_supports_apps
from mcp.server.mcpserver import Context

from flarepost import storage
from flarepost.domain import Incident, Severity
from flarepost.scopes import INCIDENTS_READ
from flarepost.tools.incidents import READS

BOARD_URI = "ui://flarepost/board.html"
# sev1 first: the board puts the worst incidents at the top.
SEVERITY_ORDER = {severity: rank for rank, severity in enumerate(Severity)}


@dataclass(frozen=True)
class Board:
    incidents: list[Incident]


apps = Apps()


@apps.tool(resource_uri=BOARD_URI, annotations=READS)
def show_incident_board(ctx: Context) -> str:
    """Show the board of incidents that are not resolved yet, worst first.

    Hosts that support it open a live board that refreshes itself; the text
    lists the same incidents for everyone else.
    """
    incidents = _worst_first()
    summary = _summary(incidents)
    if client_supports_apps(ctx):
        return f"The incident board is open and refreshes itself. {summary}"
    return summary


@apps.tool(resource_uri=BOARD_URI, visibility=["app"], annotations=READS)
def get_incident_board() -> Board:
    """The incidents that are not resolved yet, worst first, for the board to draw."""
    return Board(incidents=_worst_first())


def _worst_first() -> list[Incident]:
    """The unresolved incidents by severity. sorted() keeps them oldest first within each severity."""
    with closing(storage.connect()) as conn:
        incidents = storage.unresolved_incidents(conn)
    return sorted(incidents, key=lambda incident: SEVERITY_ORDER[incident.severity])


def _summary(incidents: list[Incident]) -> str:
    if not incidents:
        return "No incident is unresolved."
    lines = [f"#{i.id} {i.severity} {i.service}, {i.status}: {i.title}" for i in incidents]
    return f"{len(incidents)} unresolved: " + "; ".join(lines) + "."


def _board_html() -> str:
    try:
        return files("flarepost.apps").joinpath("board.html").read_text(encoding="utf-8")
    except FileNotFoundError:
        raise RuntimeError(
            "The incident board is not built. Run: npm --prefix ui ci && npm --prefix ui run build"
        ) from None


apps.add_html_resource(BOARD_URI, _board_html(), title="Incident board")

# Each tool with its hints for the host and the scope a token needs to call it.
# The board refreshes through get_incident_board, so it needs the same scope.
TOOLS = [
    (show_incident_board, READS, INCIDENTS_READ),
    (get_incident_board, READS, INCIDENTS_READ),
]