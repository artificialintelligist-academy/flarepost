// The incident board. It asks Flarepost for the unresolved incidents through the
// host, draws them, and asks again every few seconds until the host closes it.
import { App } from "@modelcontextprotocol/ext-apps";

const REFRESH_SECONDS = 5;

const rows = document.getElementById("incidents");
const empty = document.getElementById("empty");
const status = document.getElementById("status");

const app = new App({ name: "Flarepost incident board", version: "1.0.0" });
let timer = null;

function cell(text, className) {
  const td = document.createElement("td");
  // textContent, never innerHTML: titles come from users and must stay plain text.
  td.textContent = text;
  if (className) td.className = className;
  return td;
}

function render(incidents) {
  rows.replaceChildren(
    ...incidents.map((incident) => {
      const tr = document.createElement("tr");
      tr.append(
        cell(`#${incident.id}`),
        cell(incident.severity, `severity ${incident.severity}`),
        cell(incident.service),
        cell(incident.title),
        cell(incident.status),
        cell(new Date(incident.created_at).toLocaleString()),
      );
      return tr;
    }),
  );
  empty.hidden = incidents.length > 0;
}

async function refresh() {
  try {
    const result = await app.callServerTool({ name: "get_incident_board", arguments: {} });
    if (result.isError) {
      throw new Error(result.content?.[0]?.text ?? "Flarepost refused the request.");
    }
    render(result.structuredContent.incidents);
    status.textContent = `Updated at ${new Date().toLocaleTimeString()}`;
  } catch (error) {
    // Keep the last incidents on screen and say the refresh failed.
    status.textContent = `Could not refresh: ${error.message}`;
  }
}

// The host closes the board: stop asking for incidents.
app.onteardown = async () => {
  clearInterval(timer);
  return {};
};

await app.connect();
await refresh();
timer = setInterval(refresh, REFRESH_SECONDS * 1000);