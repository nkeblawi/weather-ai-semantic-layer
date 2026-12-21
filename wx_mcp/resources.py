"""
The resources: the stations covered, and each chart's CSV (held in memory for
the last charts, and read only on request so it costs no tokens until then).
A chart's CSV is also a download link (GET /csv/<id>/<name>), for clients that
can't hand a resource to the user.
"""

import logging
import secrets
import time
from collections import OrderedDict
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp_types import ResourceLink
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response
from wx_mcp.helpers import _warehouse
from wxcore import charts, db

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# Charts' CSVs are held for an hour: a link isn't a lasting address. No count cap: the
# daily call limit (WX_MCP_TOTAL_PER_DAY) bounds how many can pile up in an hour
CSV_TTL_SECONDS = 3600
CSV_ROUTE = "/csv/{chart_id}/{name}"
CHART_ROUTE = "/chart/{chart_id}/{name}"

# a PNG is about 0.2-0.6 MB, so the newest 300 charts (about 120 MB) are kept at most, within the hour
PNG_MAX_HELD = 300
DEFAULT_BASE = "http://localhost:8000"  # until configure(): tests and no-sign-in runs
GONE = "This link has expired or doesn't exist. Run the chart again for a new link."

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Classes
# ---------------------------------------------------------------------------


class ChartFiles:
    """
    Charts' CSVs or PNGs by random id, each for an hour; at most max_held, newest kept.
    In memory, so one process; a multi-process host would swap this for shared
    storage (e.g. S3 with presigned links) behind the same put/get.
    """

    def __init__(self, ttl: float = CSV_TTL_SECONDS, max_held: int | None = None):
        self.ttl = ttl
        self.max_held = max_held
        # chart id -> (file name, contents, when it was made); ids are long, so a link can't be guessed
        self._held: OrderedDict[str, tuple[str, str | bytes, float]] = OrderedDict()

    def put(self, name: str, contents: str | bytes) -> str:
        chart_id = secrets.token_urlsafe(16)
        now = time.monotonic()
        self._held[chart_id] = (name, contents, now)
        # oldest first: drop the expired ones, then any over the cap
        while self._held and now - next(iter(self._held.values()))[2] > self.ttl:
            self._held.popitem(last=False)
        while self.max_held and len(self._held) > self.max_held:
            self._held.popitem(last=False)
        return chart_id

    def get(self, chart_id: str, name: str) -> str | bytes | None:
        held = self._held.get(chart_id)
        if not held or held[0] != name or time.monotonic() - held[2] > self.ttl:
            return None
        return held[1]

    def clear(self) -> None:
        self._held.clear()

    def __len__(self) -> int:
        return len(self._held)

    def __contains__(self, chart_id: str) -> bool:
        return chart_id in self._held


CSVS = ChartFiles()
PNGS = ChartFiles(max_held=PNG_MAX_HELD)
_base_url = DEFAULT_BASE  # where download links point; set by configure()


# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------


def configure(settings) -> None:
    """
    Download links use the server's public address: the sign-in resource URL
    less its /mcp (so a tunnel or a path prefix carries over), else localhost.
    """
    global _base_url
    if settings.resource:
        _base_url = settings.resource.rstrip("/").removesuffix("/mcp")
    else:
        _base_url = f"http://localhost:{settings.port}"


def download_url(link: ResourceLink) -> str:
    """The https (or local http) download link for a chart:// CSV link."""
    chart_id, name = str(link.uri).removeprefix("chart://").split("/", 1)
    return f"{_base_url}/csv/{chart_id}/{name}"


def _csv_link(prefix: str, n: int, chart: dict) -> ResourceLink:
    """Holds the chart's CSV for fetching on request; the link costs a few tokens, the CSV none until read."""
    name = f"{prefix}.csv" if n == 1 else f"{prefix}_{n}.csv"
    chart_id = CSVS.put(name, charts.to_csv(chart))
    return ResourceLink(
        type="resource_link",
        uri=f"chart://{chart_id}/{name}",
        name=name,
        mime_type="text/csv",
        description="The chart's data as CSV; read it only if the user asks for the data",
    )


def chart_link(prefix: str, n: int, png: bytes) -> str:
    """Holds the chart's PNG for an hour; returns the address that shows it in a browser."""
    name = f"{prefix}.png" if n == 1 else f"{prefix}_{n}.png"
    return f"{_base_url}/chart/{PNGS.put(name, png)}/{name}"


def chart_csv(chart_id: str, name: str) -> str:
    """A chart's data as CSV, held for an hour while the server runs."""
    csv = CSVS.get(chart_id, name)
    if csv is None:
        raise ResourceError(
            f"no CSV {name!r} for chart {chart_id!r}: use the link exactly as given (chart_id is the text "
            "after chart:// up to the next /, name its file name); a CSV lasts an hour, until the server "
            "restarts. Run the chart tool again for a new link"
        )
    return csv


async def download_csv(request: Request) -> Response:
    """
    GET /csv/<id>/<name>: the chart's CSV as a file download. No sign-in (a
    browser click carries no token): the long random id is the only key, and
    it lasts an hour.
    """
    csv = CSVS.get(request.path_params["chart_id"], request.path_params["name"])
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    # same 404 for unknown and expired, so a probe learns nothing
    if csv is None:
        logger.info("csv download refused")
        return PlainTextResponse(GONE, status_code=404, headers=headers)
    logger.info("csv download")
    name = request.path_params["name"]
    headers["Content-Disposition"] = f'attachment; filename="{name}"'
    return Response(csv, media_type="text/csv; charset=utf-8", headers=headers)


async def show_chart(request: Request) -> Response:
    """GET /chart/<id>/<name>: the chart's PNG, shown in the browser. No sign-in, like /csv."""
    png = PNGS.get(request.path_params["chart_id"], request.path_params["name"])
    headers = {"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"}
    if png is None:
        logger.info("chart link refused")
        return PlainTextResponse(GONE, status_code=404, headers=headers)
    logger.info("chart link")
    return Response(png, media_type="image/png", headers=headers)


def stations() -> str:
    """The stations this server covers, one per line as place (code). A tool's station takes the code."""
    try:
        with _warehouse() as conn:
            return "\n".join(db.list_home_locations(conn).values())
    except (
        ToolError
    ) as exc:  # the SDK hides any other error type behind a generic message
        raise ResourceError(str(exc)) from None


def register(mcp: MCPServer) -> None:
    mcp.resource("chart://{chart_id}/{name}", mime_type="text/csv")(chart_csv)
    mcp.resource("wx://stations", mime_type="text/plain")(stations)
    mcp.custom_route(CSV_ROUTE, methods=["GET"])(download_csv)
    mcp.custom_route(CHART_ROUTE, methods=["GET"])(show_chart)
