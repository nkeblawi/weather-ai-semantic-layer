"""
What the query and chart tools share: the warehouse connection, turning a
tool's arguments into checked queries, and the data-lag hint.
"""

import functools
import logging
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, suppress
from datetime import timedelta
from databricks.sdk.errors import DatabricksError
from databricks.sql import exc as sql_exc
from mcp.server import MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp_types import ToolAnnotations
from wx_mcp.access import blocklist, limits
from wx_mcp.access import logger as usage_log
from wxcore import db, tools
from wxcore.dates import ALL_TIME_START, current_date
from wxcore.defaults import apply_defaults
from wxcore.units import natural_aggregation
from wxcore.validation import TEMP_METRICS, coerce_series, validate_queries

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

logger = logging.getLogger(__name__)

# hints added to wxcore validation messages that need another tool or a different request
ERROR_HINTS = {
    "wasn't returned by lookup_station": "Call lookup_station with the place name and use the ghcn_id it returns.",
    "start_date is in the future": "This server has past observations only, no forecasts: use a period that has already started.",
}
DATA_LAG_DAYS = 3  # observations run 1-3 days behind today
RECENT_HINT = (
    "the last 1-3 days may not be in yet; say the result is through the latest data"
)

# The warehouse cancels any query that runs longer: one costly request can't hold it for minutes.
# Generous enough for a cold warehouse's wake-up (~12 s) plus the slowest charts.
QUERY_TIMEOUT_SECONDS = 60
TIES_HINT = "ties pushed more entries into these ranks than the 15 rows shown; say the list is cut off by ties"

# a station id as GHCN writes it, e.g. USW00093738; anything else given as a station is a place
GHCN_ID = re.compile(r"[A-Z]{2}[A-Z0-9]{9}")

# a station as this server prints it, "Washington Dulles International Airport (IAD)": the code
TRAILING_CODE = re.compile(r"\(([A-Za-z0-9]{3,4})\)\s*$")

# Number of chart queries that run in parallel, each on its own session
PARALLEL_QUERIES = 6

# A token request or session the workspace refused: wrong or expired secret, or a missing scope
SIGN_IN_ERRORS = (
    "invalid_client",
    "access_denied",
    "unauthorized_client",
    "invalid_scope",
)

# A connection can't be shared between threads, so each call takes its own; an idle session doesn't
# keep the warehouse running, and still works after it stops
SESSION_MAX_AGE_SECONDS = 3600
_idle: list = []
_idle_lock = threading.Lock()


# ---------------------------------------------------------------------------
# Functions
# ---------------------------------------------------------------------------


def _answer_all(queries: list[dict]) -> list:
    """Each query's answer, in order, run at the same time on separate warehouse sessions."""

    def answer(query):
        with _warehouse() as conn:
            return db.call_answer_query(conn, query)

    with ThreadPoolExecutor(max_workers=PARALLEL_QUERIES) as pool:
        return list(pool.map(answer, queries))


def _sign_in_refused(exc: Exception) -> bool:
    """The connector's error for a refused sign-in: an OAuth error code, or HTTP 401/403."""
    text = " ".join(str(a) for a in exc.args).lower()
    status = str((getattr(exc, "context", None) or {}).get("http-code"))
    return any(code in text for code in SIGN_IN_ERRORS) or status in ("401", "403")


@contextmanager
def _session():
    """An idle session under an hour old, or a new one; back on the idle list after, unless it failed."""
    with _idle_lock:
        opened, conn = _idle.pop() if _idle else (0.0, None)
    if conn is not None and time.monotonic() - opened > SESSION_MAX_AGE_SECONDS:
        with suppress(Exception):
            conn.close()
        conn = None
    if conn is None:
        opened, conn = time.monotonic(), db.get_databricks_connection(
            QUERY_TIMEOUT_SECONDS
        )
    reuse = False
    try:
        yield conn
        reuse = True
    except ToolError:
        reuse = True  # the request was refused, the session is fine
        raise
    finally:
        if reuse:
            with _idle_lock:
                _idle.append((opened, conn))
        else:
            with suppress(Exception):
                conn.close()


@contextmanager
def _warehouse():
    """
    wxcore's warehouse connection, with its failures as plain ToolErrors. The connector already
    retries network errors, so nothing is retried here. The client never sees the raw error (it
    can name the host); the server log gets it in full.
    """
    try:
        with _session() as conn:
            yield conn
    except ToolError:
        raise
    except sql_exc.OperationalError as exc:
        # retrying never fixes credentials, so this isn't reported as a cold warehouse
        if _sign_in_refused(exc):
            logger.error(
                "warehouse sign-in refused (check the Databricks secret and scopes): %s",
                exc,
            )
            raise ToolError(
                "the server can't sign in to the weather warehouse; this is a server problem, not your "
                "request, so don't retry it"
            ) from None
        logger.warning("warehouse unreachable: %s", exc)
        raise ToolError(
            "the weather warehouse didn't respond (it may be starting up); wait a minute and try once more"
        ) from None
    except (sql_exc.Error, DatabricksError) as exc:
        if "timed out" in str(exc).lower():
            logger.warning("query stopped at the %s s timeout", QUERY_TIMEOUT_SECONDS)
            raise ToolError(
                f"this request took over {QUERY_TIMEOUT_SECONDS} seconds and was stopped; try a shorter "
                "period or fewer stations, or try once more if the warehouse was starting up"
            ) from None
        logger.error("warehouse error: %s", exc)
        if message := db.env_isolation_warning(str(exc)):
            raise ToolError(message) from None
        raise ToolError(
            "the weather warehouse couldn't run this query; this is a server problem, not your request, "
            "so don't retry it"
        ) from None


def _read_only(title: str) -> ToolAnnotations:
    """Every tool only reads the warehouse: clients can skip confirmation prompts."""
    return ToolAnnotations(
        title=title, read_only_hint=True, idempotent_hint=True, open_world_hint=False
    )


class ToolSet:
    """
    A module's tools: @tool("Title") above each, and register(mcp) adds them to a
    server. They stay at module level because the SDK sends a docstring as it is:
    nested in a function, each line of every description would gain an indent.
    """

    def __init__(self):
        self.tools = []

    def __call__(self, title: str):
        def add(fn):
            self.tools.append((fn, title))
            return fn

        return add

    def register(self, mcp: MCPServer) -> None:
        for fn, title in self.tools:
            mcp.tool(annotations=_read_only(title))(_guarded(fn))


def _guarded(fn):
    """
    fn with the blocklist and call limits checked first and one usage line after
    (wx_mcp/access); same name, docstring, and signature.
    """

    @functools.wraps(fn)
    def run(*args, **kwargs):
        user, start, outcome = limits.current_user(), time.monotonic(), "ok"
        try:
            blocklist.check(user)
            limits.check(user)
            return fn(*args, **kwargs)
        except limits.LimitError:
            outcome = "refused"
            raise
        except ToolError:
            outcome = "error"
            raise
        except Exception:
            outcome = "crash"
            raise
        finally:
            usage_log.record(user, fn.__name__, outcome, time.monotonic() - start)

    return run


def _threshold(args: dict, name: str) -> None:
    """Replaces args' <name>_operator and <name>_value with <name> = {"operator", "value"}."""
    operator, value = args.pop(f"{name}_operator"), args.pop(f"{name}_value")
    if (operator is None) != (value is None):
        raise ToolError(f"give both {name}_operator and {name}_value")
    args[name] = {"operator": operator, "value": value} if operator else None


def _queries(tool, args: dict) -> list[dict]:
    """tool(**args) as a list of queries."""
    for name in ("threshold", "size", "day_cutoff"):
        if f"{name}_operator" in args:
            _threshold(args, name)
    try:
        out = tool(**args)
    except tools.ToolArgumentError as exc:
        raise ToolError(str(exc)) from exc
    return out if isinstance(out, list) else [out]


def _find_station(conn, location: str, latitude=None, longitude=None) -> dict:
    """The lookup for a place; a station name this server printed is found by its code."""
    if code := TRAILING_CODE.search(location or ""):
        found = db.call_lookup_station(conn, code.group(1))
        if found.get("ghcn_id") and not found.get(
            "nearest_to"
        ):  # only an exact code match
            return found
    return db.call_lookup_station(conn, location, latitude, longitude)


def _resolve_places(conn, queries: list[dict]) -> None:
    """
    Swaps each station given as a place ("Chicago O'Hare", "LGA") for the station the lookup picks.
    A place the lookup can't settle (ambiguous, unknown) refuses the call with its question for the
    user, and a known place with no station near it says so, so nothing runs on a guess. The answer
    names the station, so nothing more is added.
    """
    picked = {}
    for q in queries:
        place = q.get("station_id")
        if not isinstance(place, str) or GHCN_ID.fullmatch(place):
            continue
        if place not in picked:
            found = _find_station(conn, place)
            if found.get("error"):
                raise ToolError(found["error"])
            if not found.get("ghcn_id") or found.get("ask_user"):
                message = found.get("ask_user") or f"I couldn't find {place}."
                # a place it knows, with no station near it to offer: asking again won't help
                if (
                    found.get("matched_place")
                    and not found.get("nearby")
                    and not found.get("places")
                ):
                    raise ToolError(
                        f'no station for "{place}": tell the user "{message}" and don\'t retry it under '
                        "another name"
                    )
                raise ToolError(
                    f'"{place}" is not one station yet: ask the user "{message}" word for word, then '
                    "call this tool again with their answer as the station"
                )
            picked[place] = found["ghcn_id"]
        q["station_id"] = picked[place]


def _checked(conn, queries: list[dict], plot_mode=None) -> dict:
    """Resolves places, then fills, defaults, and validates queries like the app does; returns the station info."""
    _resolve_places(conn, queries)
    stations = {}
    db.fill_station_info(conn, queries, stations)
    apply_defaults(queries)
    for q in queries:
        # valid to wxcore, but adding up daily highs gives a number that means nothing
        if natural_aggregation(q.get("metric")) == "mean" and "sum" in (
            q.get("aggregation"),
            q.get("period_aggregation"),
        ):
            degree_days = (
                "; for accumulated heating or cooling, use HDD or CDD"
                if q["metric"] in TEMP_METRICS
                else ""
            )
            raise ToolError(
                f"a total of {q['metric']} doesn't mean anything: use average, or leave the stat blank{degree_days}"
            )
    if plot_mode:
        coerce_series(queries)
    if problems := validate_queries(queries, stations, plot_mode=plot_mode):
        text = "; ".join(dict.fromkeys(problems))
        hints = [hint for match, hint in ERROR_HINTS.items() if match in text]
        raise ToolError(" ".join([text + ".", *hints]) if hints else text)
    return stations


def _recent(queries: list[dict]) -> bool:
    """
    A period ending within DATA_LAG_DAYS of today (or later), whose last days may not be in yet.
    Not the whole record, where a few days don't matter, nor a month filter that leaves those days out.
    """
    today = current_date()
    start = today - timedelta(days=DATA_LAG_DAYS)
    lag_months = {start.month, today.month}
    return any(
        q.get("end_date", "") >= start.isoformat()
        and q.get("start_date") != ALL_TIME_START
        and (not q.get("month_filter") or lag_months & set(q["month_filter"]))
        for q in queries
    )
