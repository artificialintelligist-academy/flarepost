# Flarepost

<!-- mcp-name: io.github.artificialintelligist-academy/flarepost -->

Flarepost is an MCP server for incident response. It lets an AI assistant open and track incidents, keep their timeline, read the team's runbooks and post updates to Slack. It asks the user before anything is resolved, escalated or posted. In hosts that support MCP Apps, such as Claude, it also shows a live board of the incidents that are not resolved yet.

## Run it

Flarepost needs Python 3.13 or later. With [uv](https://docs.astral.sh/uv/) there is nothing to install first:

```bash
uvx flarepost
```

It speaks MCP over stdio and keeps incidents in SQLite at `~/.flarepost/flarepost.db`.

### Claude Desktop

Add it to `claude_desktop_config.json`:

```json
{
  "mcpServers": {
    "flarepost": {
      "command": "uvx",
      "args": ["flarepost"]
    }
  }
}
```

### VS Code

Add it to `.vscode/mcp.json`:

```json
{
  "servers": {
    "flarepost": {
      "command": "uvx",
      "args": ["flarepost"]
    }
  }
}
```

To post to Slack, give the server an incoming webhook in an `env` block next to `args`, under the name `FLAREPOST_SLACK_WEBHOOK_URL`.

## What it offers

| Kind | Name | What it does |
| --- | --- | --- |
| Tool | `create_incident` | Open a new incident for a service that is failing or degraded |
| Tool | `get_incident` | Get the full details of an incident |
| Tool | `list_incidents` | List incidents, newest first, one page at a time |
| Tool | `update_incident` | Change the status or the severity, asking before an escalation |
| Tool | `resolve_incident` | Resolve an incident and record what fixed it, after the user confirms |
| Tool | `add_note` | Add findings, actions or decisions to the timeline |
| Tool | `get_timeline` | Get everything that happened in an incident, oldest first |
| Tool | `post_to_slack` | Post an incident update to Slack, after the user confirms |
| Tool | `post_incident_digest` | Post one update for every open incident, after the user confirms |
| Tool | `draft_status_update` | Start a Slack update for the user to review |
| Tool | `revise_status_update` | Replace the text of a draft |
| Tool | `publish_status_update` | Post a reviewed draft to Slack |
| Tool | `discard_status_update` | Throw a draft away |
| Tool | `show_incident_board` | Show the unresolved incidents, worst first, as a live board in hosts with MCP Apps and as text everywhere else |
| Tool (app only) | `get_incident_board` | What the board calls every few seconds to refresh itself; hosts keep it from the model |
| Resource | `flarepost://runbooks/{service}` | Runbooks for `auth-service`, `checkout-api` and `payments-api` |
| Resource | `ui://flarepost/board.html` | The incident board, an MCP App |
| Resource template | `flarepost://incidents/{incident_id}` | One incident |
| Resource template | `flarepost://incidents/{incident_id}/timeline` | Its timeline |
| Prompt | `write_postmortem` | Draft a blameless postmortem from an incident, its timeline and its runbook |

The confirmations use form elicitation. A client that cannot show one gets the spec's `-32021` error, and nothing changes.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `FLAREPOST_DB` | `~/.flarepost/flarepost.db` | A SQLite file path, or a `postgresql://` URL |
| `FLAREPOST_SLACK_WEBHOOK_URL` | not set | Slack incoming webhook. Without it the Slack tools explain that Slack is not configured |
| `FLAREPOST_LOG_LEVEL` | `INFO` | Logs are JSON lines on stderr |
| `OTEL_EXPORTER_OTLP_ENDPOINT` | not set | Export OpenTelemetry traces over OTLP/HTTP |

## A shared deployment

`flarepost --http` serves Streamable HTTP. To run several replicas behind OAuth 2.1, with PostgreSQL, rate limits in Redis and traces in Jaeger, start from [`compose.yaml`](https://github.com/artificialintelligist-academy/flarepost/blob/main/compose.yaml) or the manifests in [`k8s/`](https://github.com/artificialintelligist-academy/flarepost/tree/main/k8s).

## Development

You need [uv](https://docs.astral.sh/uv/) and Node.js 20 or later. The incident board lives in `ui/` and is built into the Python package, so build it once before running the server or the tests, and again after changing it:

```bash
npm --prefix ui ci
npm --prefix ui run build
uv sync
uv run pytest
```

CI also runs the official [MCP conformance suite](https://github.com/modelcontextprotocol/conformance) against the server, with the expected failures listed in [`conformance/expected-failures.yml`](https://github.com/artificialintelligist-academy/flarepost/blob/main/conformance/expected-failures.yml).

## License

[MIT](https://github.com/artificialintelligist-academy/flarepost/blob/main/LICENSE)