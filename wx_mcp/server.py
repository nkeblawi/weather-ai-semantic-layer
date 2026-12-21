"""
The weather MCP server: lookup_station, the wxcore.tools query tools, and the
chart tools (a PNG of the app's chart, plus a CSV resource fetched on request).

Run from the repo root: .venv/bin/python -m wx_mcp.server
(MCP Inspector: Streamable HTTP, http://127.0.0.1:8000/mcp)
"""

import asyncio
import sys
from pathlib import Path
from urllib.parse import urlparse
from dotenv import load_dotenv
from mcp.server import MCPServer
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from wx_mcp import pages, prompts, resources
from wx_mcp.access import auth, blocklist, limits
from wx_mcp.access import logger as usage_log
from wx_mcp.access import settings as config
from wx_mcp.tools import charts, queries
from wxcore import db
from wxcore.units import METRIC_LABELS

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Local names the server always answers to, at any port (Host header, and http origins)
LOCAL_HOSTS = ["127.0.0.1", "localhost", "[::1]"]

# Sent to clients at connect, for their model's prompt: how to run a
# conversation over these tools (each tool's own rules are in its description)
INSTRUCTIONS = """\
Past weather observations (temperature, rain, snow, wind) at stations in the US and Canada; no forecasts.
- Start with lookup_station for the place the user named, and pass its ghcn_id to the other tools.
  Never guess a ghcn_id or reuse one from memory.
- When something you need is missing (a place, a period, which measurement), ask the user once for all of
  it. Their reply answers that question: put it together with what they first asked and call the tool,
  rather than asking again or treating the reply as a new question. Don't fill in anything neither
  message says.
- Prefer a period kind ("last_years", "season", ...) over working dates out yourself.
- Name what the results give: a count's matching_days with their dates and values, and an extreme's date.
- Metrics: {metrics}.
- Values and thresholds are in °F and inches. Data runs 1-3 days behind today (non-US stations 2-3).
- If the user wants °C or metric, convert in your reply: °C = (°F - 32) x 5/9, mm = inches x 25.4. A
  difference (a departure from normal, a gap between stations or periods, a change) and a degree-day total
  convert by x 5/9 only, with no -32: +9°F is +5°C. Convert a °C or metric threshold to °F or inches before
  calling a tool (30°C is 86°F). Charts stay in °F and inches: say so when you show one.
- Chart tools return a PNG: show it to the user, and describe it only from the summaries or rows. Terminal
  clients may not display images: unless you know the user can see it, don't say "the chart above", and give
  the file path if your client saved one. Pass on any notes the result gives (they qualify the chart). Give
  the user any csv_links as they are, to download the data; never rebuild or retype the data yourself.
""".format(
    metrics=", ".join(
        f"{code} {label.lower()}" for code, label in METRIC_LABELS.items()
    )
)


def build(settings: config.Settings | None = None) -> MCPServer:
    """The server with its tools; with settings.issuer, every request needs a valid sign-in token."""
    sign_in = {}
    if settings and settings.issuer:
        sign_in = {
            "auth": AuthSettings(
                issuer_url=settings.issuer,
                resource_server_url=settings.resource,
                validate_token_resource=False,  # JwtVerifier checks the audience itself
            ),
            "token_verifier": auth.JwtVerifier(settings.issuer, settings.resource),
        }
    # subscriptions=False: refuse subscriptions/listen (newer protocol). The server never pushes
    # events (its tools and resources don't change while it runs), and an open listen stream
    # would hold each connection, and a Cloud Run instance, for up to the 5-minute request limit
    server = MCPServer(
        name="weather", instructions=INSTRUCTIONS, subscriptions=False, **sign_in
    )
    for module in (queries, charts, resources, prompts, pages):
        module.register(server)
    return server


def allowed_requests(settings: config.Settings) -> TransportSecuritySettings:
    """
    /mcp answers only requests addressed to this server: its public host (from
    WX_MCP_RESOURCE) or a local name. Stops DNS rebinding, which the SDK only
    guards on its own when bound to 127.0.0.1, not 0.0.0.0. A refusal is logged
    with the Host or Origin it saw.
    """
    hosts = [f"{h}:*" for h in LOCAL_HOSTS]
    origins = [f"http://{h}:*" for h in LOCAL_HOSTS]
    if settings.resource:
        public = urlparse(settings.resource)
        hosts.append(public.netloc)
        origins.append(f"{public.scheme}://{public.netloc}")
    return TransportSecuritySettings(
        enable_dns_rebinding_protection=True,
        allowed_hosts=hosts,
        allowed_origins=origins,
    )


mcp = build()  # no sign-in: what the tests and MCP Inspector's no-auth runs use


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def main() -> None:
    load_dotenv(Path(__file__).resolve().parent.parent / ".env")
    try:
        settings = config.load()
    except config.SettingsError as e:
        sys.exit(f"weather MCP server not started: {e}")
    try:
        server = build(settings)
    except auth.AuthError as e:
        sys.exit(f"weather MCP server not started: sign-in: {e}")
    blocklist.configure(settings.blocklist)
    limits.configure(settings)
    resources.configure(settings)
    usage_log.configure()

    async def start_warehouse_first(ctx, call_next):
        if ctx.method in ("initialize", "server/discover", "tools/list"):
            try:
                await asyncio.to_thread(db.start_warehouse)
            except Exception as exc:
                print(f"warehouse start failed: {exc}", file=sys.stderr)
        return await call_next(ctx)

    server.middleware.append(start_warehouse_first)
    print(
        f"weather MCP server: catalog {db.catalog()}, limits {settings.user_per_minute}/min "
        f"and {settings.user_per_day}/day per user, {settings.total_per_day}/day in total, "
        f"blocklist {'on' if settings.blocklist else 'off'}, sign-in {settings.issuer or 'off'}, "
        f"listening on {settings.host}:{settings.port}"
    )
    try:
        server.run(
            "streamable-http",
            host=settings.host,
            port=settings.port,
            transport_security=allowed_requests(settings),
            # no MCP sessions: each request stands alone, so nothing (like a chart's image) is held
            # after its reply; the client keeps the conversation, the server never needed it
            stateless_http=True,
        )
    except KeyboardInterrupt:
        pass  # Ctrl-C: uvicorn has already shut down; skip the traceback
    print("weather MCP server stopped")


if __name__ == "__main__":
    main()
