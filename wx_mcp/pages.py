"""
The public web pages: the home page (GET /), the privacy policy (GET /privacy)
and the home page's chart images (GET /img/<name>), from wx_mcp/site/. Read
once at startup and served from memory, with no sign-in (Google's sign-in app
needs both pages public) and no warehouse.
"""

from pathlib import Path
from mcp.server import MCPServer
from starlette.requests import Request
from starlette.responses import PlainTextResponse, Response

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

SITE = Path(__file__).resolve().parent / "site"
IMAGE_TYPES = {".webp": "image/webp", ".png": "image/png"}
HEADERS = {
    # the pages' own inline styles and images only: no scripts, nothing from elsewhere, no framing
    "Content-Security-Policy": (
        "default-src 'none'; img-src 'self'; style-src 'unsafe-inline'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cache-Control": "public, max-age=3600",
}
NOT_FOUND = "Not found."

# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------

# path -> (body, media type); only these are ever served, so no request names another file
PAGES = {
    "/": ((SITE / "index.html").read_bytes(), "text/html; charset=utf-8"),
    "/privacy": ((SITE / "privacy.html").read_bytes(), "text/html; charset=utf-8"),
}
IMAGES = {
    f.name: (f.read_bytes(), IMAGE_TYPES[f.suffix])
    for f in sorted((SITE / "img").iterdir())
    if f.suffix in IMAGE_TYPES
}


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


async def page(request: Request) -> Response:
    body, media_type = PAGES[request.url.path]
    return Response(body, media_type=media_type, headers=HEADERS)


async def image(request: Request) -> Response:
    if (found := IMAGES.get(request.path_params["name"])) is None:
        return PlainTextResponse(NOT_FOUND, status_code=404, headers=HEADERS)
    body, media_type = found
    return Response(body, media_type=media_type, headers=HEADERS)


def register(mcp: MCPServer) -> None:
    for path in PAGES:
        mcp.custom_route(path, methods=["GET"])(page)
    mcp.custom_route("/img/{name}", methods=["GET"])(image)
