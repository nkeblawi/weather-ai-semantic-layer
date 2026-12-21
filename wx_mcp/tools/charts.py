"""
The chart tools: the app's chart as a PNG, the numbers the client's model may
quote, and a CSV link when the chart has many points.
"""

from contextvars import ContextVar

import vl_convert
from mcp.server.mcpserver import Image
from mcp.server.mcpserver.exceptions import ToolError
from wx_mcp import fields
from wx_mcp.helpers import (
    RECENT_HINT,
    TIES_HINT,
    ToolSet,
    _answer_all,
    _checked,
    _queries,
    _recent,
    _warehouse,
)
from wx_mcp.resources import _csv_link, chart_link, download_url
from wxcore import answers, charts, db, series, tools
from wxcore.validation import PLOT_EXPLICIT

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# chart config
PNG_WIDTH = 1080  # the app stretches charts to the page; a PNG needs a width
PNG_SCALE = (
    1.4  # pixels per layout unit: charts come out about 1,580 px wide (2x was 2,258 px)
)
CSV_POINTS = 24  # charts with this many points or more get a CSV (the app's button needs more than 24)
LEGEND_NOTE = "Click a legend item to hide or show it."  # wxcore's note; a PNG has nothing to click
CSV_HINT = (
    "give the user the csv_links to download the chart's data (each works for an hour); never "
    "rebuild or retype the data yourself: if you can't pass a link on, say so"
)

# whether the calling app shows a tool's image (set per request by note_client): Claude does; ChatGPT
# and Gemini don't, and their models think they did, so they always get a link (Claude doesn't: told to
# link, it stopped showing the chart)
SHOWS_IMAGES = ContextVar("shows_images", default=True)
CHART_HINT = (
    "always give the user the chart_links as they are, so they can open each chart in a browser "
    "(each works for an hour), even if you showed the image; never say a chart is shown above"
)
NO_DATA = (
    "no observations for this station and period: check the period is within the station's record, "
    "or ask the user about a nearby station from lookup_station"
)


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------


def _png(chart: dict) -> bytes:
    """The app's chart (charts.chart_spec) as a PNG, on white at PNG_WIDTH."""
    spec = charts.chart_spec(chart)
    spec.update(width=PNG_WIDTH, background="white")
    return vl_convert.vegalite_to_png(spec, scale=PNG_SCALE)


def _chart(tool, args: dict) -> list:
    """tool(**args)'s series queries, answered and drawn like the app's /plot turn."""
    tool_name = tool.__name__

    # station_2/3 and metric_2 (single fields, so no JSON lists to type) become wxcore's lists
    for name, extra in (
        ("station", ("station_2", "station_3")),
        ("metric", ("metric_2",)),
    ):
        if more := [v for v in (args.pop(k, None) for k in extra) if v]:
            args[name] = [args[name], *more]
    queries = _queries(tool, args)
    with _warehouse() as conn:
        stations = _checked(conn, queries, PLOT_EXPLICIT)

    # e.g. IAD_DCA_chart_over_time: the stations in line order (ghcn_id if no IATA code), then the tool
    ids = list(dict.fromkeys(q["station_id"] for q in queries))
    prefix = "_".join([*(stations[i].get("iata") or i for i in ids), tool_name])

    # each series' query, its normals and its records (when the chart has them), all run at once
    parts = [
        (entry, series.baseline_entry(entry), series.records_entry(entry))
        for entry in queries
    ]
    results = iter(_answer_all([q for part in parts for q in part if q]))
    series_list = []

    for entry, base_entry, rec_entry in parts:
        result = next(results)
        base_result = next(results) if base_entry else None
        rec_result = next(results) if rec_entry else None
        series_list.append(
            series.build_series(
                entry, result, base_result, stations, records_result=rec_result
            )
        )

    drawn = series.group_charts(series_list)
    if not drawn:
        raise ToolError(NO_DATA)

    links = [
        _csv_link(prefix, n, c)
        for n, c in enumerate(drawn, 1)
        if sum(len(s["points"]) for s in c["series"]) >= CSV_POINTS
    ]

    pngs = [_png(c) for c in drawn]
    result = {"summaries": series.phrasing_summaries(series_list)}
    linked = not SHOWS_IMAGES.get()
    if linked:
        result["chart_links"] = [chart_link(prefix, n, png) for n, png in enumerate(pngs, 1)]
    if links:
        result["csv_links"] = [download_url(link) for link in links]

    # the captions the app shows under a chart, less the one for its clickable legend
    notes = dict.fromkeys(
        note for c in drawn for note in c["notes"] if note != LEGEND_NOTE
    )
    if notes:
        result["notes"] = list(notes)
    steps = [RECENT_HINT] * _recent(queries) + [CHART_HINT] * linked + [CSV_HINT] * bool(links)
    if steps:
        result["next_steps"] = "; ".join(steps)

    return [*(Image(data=png, format="png") for png in pngs), result, *links]


async def note_client(ctx, call_next):
    """Server middleware: notes whether this request's app shows images, from its User-Agent."""
    # no HTTP request: a local app (stdio, tests); Claude's requests say Claude-User
    request = getattr(ctx, "request", None)
    agent = request.headers.get("user-agent", "") if request is not None else "Claude"
    SHOWS_IMAGES.set(agent.startswith("Claude"))
    return await call_next(ctx)


def _ranking_chart(tool, args: dict) -> list:
    """tool(**args)'s ranked query, answered and drawn as bars like the app's /plot of a ranking."""
    [query] = _queries(tool, args)
    with _warehouse() as conn:
        stations = _checked(conn, [query], PLOT_EXPLICIT)
        payload = answers.build_answer_payload(
            query, db.call_answer_query(conn, query), stations
        )
    table = answers.ranking_table(payload)
    if not table["rows"]:
        raise ToolError(NO_DATA)
    chart = answers.ranking_chart(payload, table)
    if chart["notes"]:
        payload["notes"] = chart["notes"]
    # e.g. DEN_events: the station's code (ghcn_id if none), then the tool
    sid = query["station_id"]
    png = _png(chart)
    linked = not SHOWS_IMAGES.get()
    if linked:
        payload["chart_links"] = [
            chart_link(f"{stations[sid].get('iata') or sid}_{tool.__name__}", 1, png)
        ]
    steps = (
        [RECENT_HINT] * _recent([query])
        + [CHART_HINT] * linked
        + [TIES_HINT] * bool(payload.get("rows_truncated"))
    )
    if steps:
        payload["next_steps"] = "; ".join(steps)
    return [Image(data=png, format="png"), payload]


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


tool = ToolSet()
register = tool.register


@tool("Chart over time")
def chart_over_time(
    station: fields.Station,
    metric: fields.Metric,
    station_2: fields.Station2 = None,
    station_3: fields.Station3 = None,
    metric_2: fields.Metric2 = None,
    grain: fields.Grain | None = None,
    season: fields.Season | None = None,
    stat: fields.PeriodStat | None = None,
    trend: bool = False,
    against_normal: fields.AgainstNormal | None = None,
    baseline: fields.Baseline = None,
    months: list[int] | None = None,
    period: fields.Period = None,
):
    """
    A chart of values over time: "plot July highs since 1990", "chart yearly snowfall", "graph this
    year's temperatures against normal".
    - One point per grain; blank picks from the span (daily up to a year, monthly up to 30 years,
      else yearly). season (with or without grain season) gives one season across years.
    - months keeps only those calendar months; with yearly points, one month gives that month
      each year ("July highs since 1990": months [7]) and a season's months give that season.
    - station_2 / station_3 compare stations, metric_2 adds a metric: one line each (at most 4
      lines: stations x metrics).
    - trend adds a trend line; against_normal overlay or anomaly compares with the 1991-2020
      normals (or baseline).
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. metric TMAX, grain year, trend true.
    """
    return _chart(tools.chart_over_time, locals())


@tool("Chart typical year")
def chart_climatology(
    station: fields.Station,
    metric: fields.Metric,
    by: fields.ClimatologyBy,
    station_2: fields.Station2 = None,
    station_3: fields.Station3 = None,
    metric_2: fields.Metric2 = None,
    stat: fields.PeriodStat | None = None,
    normal: bool = False,
    months: list[int] | None = None,
    period: fields.Period = None,
):
    """
    A chart of the typical year: "plot average highs by month", "chart normal monthly rainfall",
    "graph the typical temperature through the year".
    - One point per calendar month, season, week, or day of the year (day: 366 smoothed points).
    - Over the whole record, the period, or with normal on the 1991-2020 normals (not both normal
      and a period).
    - station_2 / station_3 compare stations, metric_2 adds a metric: one line each (at most 4
      lines: stations x metrics).
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. metric TMAX, metric_2 TMIN, by month, normal true.
    """
    return _chart(tools.chart_climatology, locals())


@tool("Chart day counts")
def chart_count_days(
    station: fields.Station,
    per: fields.CountPer,
    condition: fields.Condition | None = None,
    metric: fields.Metric | None = None,
    threshold_operator: fields.Operator | None = None,
    threshold_value: float | None = None,
    season: fields.Season | None = None,
    trend: bool = False,
    against_normal: fields.AgainstNormal | None = None,
    baseline: fields.Baseline = None,
    period: fields.Period = None,
):
    """
    A chart of how many days met a condition or threshold: "plot 90-degree days per year",
    "chart freeze days each winter", "graph snow days by month".
    - Give a condition or a metric with threshold_operator and threshold_value, not both.
      Thresholds are in °F or inches: "90-degree days" is TMAX >= 90.
    - per year, season (with season set), snow_season (July-June), or month counts each period;
      month_of_year, season_of_year, or week_of_year averages the count over the years.
    - trend adds a trend line; against_normal compares with the 1991-2020 normals (or baseline).
    - One station only. No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. per year, metric TMAX, threshold_operator >=, threshold_value 90, trend true.
    """
    return _chart(tools.chart_count_days, locals())


@tool("Chart odds")
def chart_odds(
    station: fields.Station,
    by: fields.ClimatologyBy,
    condition: fields.Condition | None = None,
    metric: fields.Metric | None = None,
    threshold_operator: fields.Operator | None = None,
    threshold_value: float | None = None,
    period: fields.Period = None,
):
    """
    A chart of the percent of years with at least one day meeting a condition or threshold: "plot
    the chance of measurable snow by week", "chart the odds of a 90-degree day by month".
    - One point per calendar month, season, week, or day of the year.
    - Give a condition or a metric with threshold_operator and threshold_value, not both.
    - One station only. No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. by week, condition measurable_snow.
    """
    return _chart(tools.chart_odds, locals())


@tool("Chart dates by year")
def chart_dates_by_year(
    station: fields.Station,
    which: fields.DatesWhich,
    condition: fields.Condition | None = None,
    metric: fields.Metric | None = None,
    threshold_operator: fields.Operator | None = None,
    threshold_value: float | None = None,
    half_year: fields.HalfYear | None = None,
    trend: bool = False,
    period: fields.Period = None,
):
    """
    A chart of the first or last date something happened each year: "plot the last spring freeze
    each year", "chart first snow dates", "graph the growing season length".
    - which first or last draws one line; both draws the last spring and first fall dates;
      growing_season draws the days between them (a freeze unless you give another condition).
    - Give a condition or a metric with threshold_operator and threshold_value, not both.
    - Freezes with first or last: half_year spring for the last freeze, fall for the first.
      Snowfall is grouped by snow season (July-June): leave half_year blank.
    - trend adds a trend line. One station only. No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. which growing_season, trend true.
    """
    return _chart(tools.chart_dates_by_year, locals())


@tool("Chart histogram")
def chart_histogram(
    station: fields.Station,
    metric: fields.Metric,
    per: fields.HistogramPer | None = None,
    season: fields.Season | None = None,
    stat: fields.PeriodStat | None = None,
    months: list[int] | None = None,
    period: fields.Period = None,
):
    """
    A histogram (distribution) of values: "plot the distribution of daily highs", "histogram of
    summer average highs", "show the spread of yearly snowfall".
    - per blank: daily values. per year, season (with season set), snow_season, or month: each
      period's average or total (stat overrides the metric's usual one).
    - season and stat need per. months keeps only those calendar months; with per year, one month
      gives that month each year ("each July's average high": per year, months [7]) and a
      season's months give that season.
    - One station only. No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. metric TMAX, months [7].
    """
    return _chart(tools.chart_histogram, locals())


@tool("Chart climate graph")
def chart_climate_graph(
    station: fields.Station,
    baseline: fields.Baseline = None,
    period: fields.Period = None,
):
    """
    An NWS-style daily climate graph: daily highs and lows over the normal and record ranges:
    "plot a climate graph for Dulles in 2024", "show this year against normal and records".
    - A period of up to a year; no period: this year to date.
    - One station only. Normals are 1991-2020 unless baseline is given.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. period {"kind": "absolute_year", "year": 2024}.
    """
    return _chart(tools.chart_climate_graph, locals())


@tool("Chart running total")
def chart_running_total(
    station: fields.Station,
    metric: fields.RainOrSnow,
    period: fields.Period = None,
    period_2: fields.Period = None,
    period_3: fields.Period = None,
    period_4: fields.Period = None,
    against_normal: bool = False,
    baseline: fields.Baseline = None,
):
    """
    A chart of rain or snow accumulating day by day: "plot accumulated snowfall this winter",
    "compare 2009-10 snowfall with 2024-25", "year-to-date rain against normal".
    - period_2 to period_4 add periods of up to a year, one line each, lined up by day.
    - No period: this year (or snow season for SNOW) to date.
    - against_normal adds the normal accumulation (1991-2020, or baseline). One station only.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. metric SNOW, period {"kind": "snow_season", "year": 2010}, period_2 {"kind": "snow_season", "year": 2025}.
    """
    return _chart(
        tools.chart_running_total,
        {
            "station": station,
            "metric": metric,
            "periods": [p for p in (period, period_2, period_3, period_4) if p],
            "against_normal": against_normal,
            "baseline": baseline,
        },
    )


@tool("Chart station difference")
def chart_station_difference(
    station: fields.Station,
    other_station: fields.Station,
    metric: fields.Metric,
    grain: fields.Grain | None = None,
    season: fields.Season | None = None,
    stat: fields.PeriodStat | None = None,
    trend: bool = False,
    period: fields.Period = None,
):
    """
    A chart of one station's values minus another's over time: "plot how much warmer Reagan is than
    Dulles", "chart the snowfall difference between two cities".
    - One line around zero: station minus other_station. To draw both stations as their own lines,
      use chart_over_time with station_2.
    - One point per grain; blank picks from the span. trend adds a trend line of the gap.
    - Summaries give the gap over the years both stations have: positive means station is higher.
    - No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. metric TMAX, grain year, station "DCA", other_station "IAD".
    """
    return _chart(tools.chart_station_difference, locals())


@tool("Chart climograph")
def chart_climograph(
    station: fields.Station,
    precip: fields.RainOrSnow | None = None,
    normal: bool = False,
    period: fields.Period = None,
):
    """
    A climograph: monthly average highs and lows as lines with monthly rain or snow totals as bars:
    "plot a climograph for Dulles", "show the climate of Denver with snowfall".
    - precip blank: PRCP. Over the whole record, the period, or with normal on the 1991-2020
      normals (not both normal and a period). One station only.
    - Returns the chart as a PNG: show it to the user. Describe it from summaries, never guessing
      at points. chart_links (to open the chart) and csv_links, when present, are for the user:
      pass them on as given,
      and never rebuild the data yourself.
    e.g. normal true.
    """
    return _chart(
        tools.chart_climograph,
        {
            "station": station,
            "precip": precip or "PRCP",
            "normal": normal,
            "period": period,
        },
    )


@tool("Chart a ranking")
def chart_ranking(
    station: fields.Station,
    metric: fields.Metric,
    ranking_of: fields.RankingOf,
    order: fields.Order,
    n: fields.N = None,
    measure: fields.Measure | None = None,
    season: fields.Season | None = None,
    months: list[int] | None = None,
    period: fields.Period = None,
):
    """
    A ranking as a bar chart: "plot the 10 biggest snowstorms", "chart the 5 hottest days", "graph
    the snowiest winters".
    - ranking_of: day, storm (metric PRCP or SNOW), or whole periods: month, year, season (with
      season set), or snow_season (SNOW only, July-June).
    - order highest or lowest; for storms, largest or smallest.
    - measure only for storms: duration ranks by length in days ("longest rainy spells").
    - months only for days and periods ("hottest January days": months [1]). No period: the whole record.
    - Returns the chart as a PNG: show it to the user. Describe it from the result's rows, never
      guessing at bars.
    e.g. metric SNOW, ranking_of storm, order highest, n 10.
    """
    args = {
        "station": station,
        "metric": metric,
        "ranked": True,
        "n": n,
        "period": period,
    }
    if ranking_of != "storm" and measure:
        raise ToolError("measure is only for ranking_of storm: leave it blank")
    if ranking_of in ("day", "storm") and season:
        raise ToolError(
            "season is only for ranking whole periods: use months for a day, or leave it blank"
        )
    if ranking_of == "storm":
        if months:
            raise ToolError(
                "months isn't available for ranking_of storm: leave it blank"
            )
        select = "largest" if order == "highest" else "smallest"
        return _ranking_chart(
            tools.events, {**args, "select": select, "measure": measure}
        )
    if ranking_of == "day":
        return _ranking_chart(
            tools.extreme_days, {**args, "order": order, "months": months}
        )
    return _ranking_chart(
        tools.compare_periods,
        {
            **args,
            "period_type": ranking_of,
            "select": order,
            "season": season,
            "months": months,
        },
    )
