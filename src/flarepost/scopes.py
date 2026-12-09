"""Flarepost's OAuth scopes. Each one names something a token lets a client do for the user.

They are flat: incidents:write does not include incidents:read. The spec asks
servers to honour scope hierarchies, and Flarepost simply has none.
"""

INCIDENTS_READ = "incidents:read"
INCIDENTS_WRITE = "incidents:write"
SLACK_POST = "slack:post"