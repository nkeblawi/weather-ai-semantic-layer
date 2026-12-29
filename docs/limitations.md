# Known Limitations

What to know about the app's data, dates, and charts before relying on an answer.

- **Station-derived normals.** Normals come from the station's raw GHCN-D observations, so they can differ slightly from NOAA's official normals, which include adjustments and gap-filling. Charts note this.

- **Trend lines on uncorrected data.** Trends include station artifacts (instrument changes, site moves) as well as climate signal.

- **Observation data falls 1-3 days behind.** Ingest processes on the backend run at different times of day for different data sources, so observations typically run 2 days behind meaning "yesterday's" observations may not yet be available.

- **Dates are UTC.** "Today", "yesterday" and "the last 7 days" are counted from the UTC date, whatever the server's clock. In the US, UTC's date turns over in the evening (7 pm ET, 8 pm in summer), so after that "today" is already tomorrow's date.

- **Non-US stations.** Their data comes from GHCN only (ACIS only covers US stations), and NOAA receives it later, so non-US observations typically run 2-3 days behind. Values are shown in US units (°F, inches) by default.

- **Gaps at particular stations.** Some stations' GHCN records have gaps, so totals and averages for those years are incomplete. The main ones are below; every station's long gaps are in [station_lineage.md](station_lineage.md).

  - **Denver, snowfall before 2006:** the record starts at the current airport in 1994, and GHCN has no usable snowfall for 1995-2005 (missing, or rejected by NOAA's quality checks).

  - **New York JFK, precipitation and snow before 1959:** GHCN has only scattered precipitation from mid-1950 through 1958 and no snow for 1951-1958, though temperature is continuous.

- **NOAA revisions arrive late, and only for recent data.** The nightly GHCN ingest re-reads the last few months of each station's file, so NOAA's changes to those values (corrections, or quality flags added later) are picked up, but reach the analytics tables only with the monthly `wx_ghcn_validation_sync` job (the 1st, 2 am ET). Changes to older values aren't picked up unless the station is re-ingested in full; the next sync then applies them.

- **No teleconnections.** Teleconnections need to be ingested from different data source(s). This has not been developed and is outside of the current scope. That may change in the future, however.

- **ChatGPT and Gemini don't show MCP charts in the chat.** ChatGPT gets each chart's PNG but doesn't display it (it may say it did), and Gemini drops the image. So for any assistant other than Claude, told apart by its user agent, the server also gives a link to the chart, which opens in the browser for an hour. Claude shows the chart itself and gets no link.
