# MCP Server

`wx_mcp/` is an [MCP](https://modelcontextprotocol.io) server that exposes the same query layer as the Streamlit app to any MCP client, so the client's own model resolves the question instead of the app's skill. Its tools are task-shaped: each one takes only the fields its kind of question needs, so most invalid combinations can't be expressed.

## Tools

- `lookup_station`: resolves a place to a station. Optional: every other tool also takes the place itself as `station` (or a `ghcn_id`), looks it up inside the call (the answer names the station that answered); a place it can't settle comes back as the question to ask the user

- `list_stations`: the stations covered in one country; with no country, it names the countries covered and asks which one

- `summarize_days`, `extreme_days`, `count_days`, `record_days`, `calendar_day`, `first_last_date`, `events`, `compare_periods`: single-answer questions

- `chart_over_time`, `chart_climatology`, `chart_count_days`, `chart_odds`, `chart_dates_by_year`, `chart_histogram`, `chart_climate_graph`, `chart_running_total`, `chart_station_difference`, `chart_climograph`, `chart_ranking`: return a PNG of the app's chart and the numbers behind it, plus, for charts with 24 or more points, the data as a CSV: a `chart://` resource link and a download link (`csv_links`)

The tools are built on `wxcore/tools.py` and `wxcore/defaults.py`, then run through the same validation and `answer_query` call as the app.

## Resources

A client or user reads these; a model only sees one if it's attached.

- `wx://stations`: the stations covered, one per line as place (code)

- `chart://{chart_id}/{name}`: a chart's data as CSV, linked from the chart result

The same CSV is also served at `GET /csv/{chart_id}/{name}` for an hour, so a person can download it from clients that can't hand a resource over (claude.ai retyped one instead). The link is built from `WX_MCP_RESOURCE` less its `/mcp`, or `http://localhost:<port>` with sign-in off.

Assistants that don't display a tool's images (ChatGPT, Gemini, and any client whose user agent doesn't start with `Claude`) also get `chart_links`: each chart's PNG at `GET /chart/{chart_id}/{name}.png`, shown in the browser for an hour, with no sign-in, like the CSVs. The newest 300 are kept. Claude shows the image itself, so its results carry no chart link.

## Prompts

A user starts these from the client's menu or slash commands; some clients don't support them.

- `examples`: example questions and charts to try

## Running it

`wx_mcp/requirements.txt` pins everything the server needs: its own dependencies and `wxcore`'s, at the same versions as the app's `requirements.txt`. If you upgrade one of those shared packages in the app, upgrade it here too. The server reads the same `.env` as the app and needs no Anthropic key. Run it from the repo root:

```bash
pip install -r wx_mcp/requirements.txt
pip install -e .
.venv/bin/python -m wx_mcp.server
```

It serves Streamable HTTP at `http://127.0.0.1:8000/mcp`, and prints its catalog, limits, sign-in and address when it starts. To connect Claude Code:

```bash
claude mcp add --transport http weather http://127.0.0.1:8000/mcp
```

## Settings

All settings come from the environment or `.env`. The server checks them at startup and refuses to start, naming every problem, if any are wrong.

| Setting | Default | What it does |
| --- | --- | --- |
| `WX_CATALOG` | required | `weather_dev` or `weather` (prod) |
| `DATABRICKS_SERVER`, `DATABRICKS_HTTP`, `DATABRICKS_CLIENT`, `DATABRICKS_SECRET` | required | the warehouse and its service principal; checked by name only |
| `WX_MCP_USER_PER_MINUTE` | 10 | calls per user per minute |
| `WX_MCP_USER_PER_DAY` | 200 | calls per user per day |
| `WX_MCP_TOTAL_PER_DAY` | 2000 | calls per day from everyone, to protect the warehouse quota the app and ingest jobs share |
| `WX_MCP_BLOCKLIST` | off | a file of users refused every call, one per line; reread when it changes |
| `WX_MCP_ISSUER`, `WX_MCP_RESOURCE` | off | sign-in: set both or neither (see below) |
| `WX_MCP_HOST` | `127.0.0.1` | where the server listens; the Docker image sets `0.0.0.0` |
| `WX_MCP_PORT` | 8000 | the port it listens on |

Each call is logged to stderr as one JSON line with its user, tool, outcome and time taken. The log and the blocklist hold user IDs, so keep them out of commits, issues and docs.

## Sign-in

With `WX_MCP_ISSUER` and `WX_MCP_RESOURCE` set, every request needs a sign-in token, and the limits count per user. `WX_MCP_ISSUER` is the OAuth provider's issuer (WorkOS AuthKit); `WX_MCP_RESOURCE` is this server's MCP URL, which each token must name as its audience. Both must be https, except on localhost. Clients find the provider through the server and sign the user in themselves. Claude Code and MCP Inspector are tested; ChatGPT and claude.ai are next.

Without sign-in, every caller shares one set of limits and anyone who can reach the server can use it. Run it that way only on your own machine, and never behind a tunnel or on a public host.

## Docker

The `Dockerfile` and `.dockerignore` at the repo root build an image with only `wxcore/`, `wx_mcp/` and `pyproject.toml`; `.env` and the blocklist never go into it. The build fails if the server can't import, and the server runs as a user without root.

```bash
docker build -t weather-mcp .
docker run --rm --env-file .env -p 127.0.0.1:8000:8000 weather-mcp
```

- Publish the port on `127.0.0.1` as above, not as `-p 8000:8000`, so only your machine can reach it.

- `/mcp` only answers requests addressed to the host in `WX_MCP_RESOURCE` or a local name (`localhost`, `127.0.0.1`, `[::1]`), which guards against DNS rebinding. Behind a proxy or tunnel, set `WX_MCP_RESOURCE` to the public URL, or requests addressed to it are refused with 421.

- `--env-file` takes values as written, so don't quote them in `.env`.

- To use a blocklist, mount the file and point `WX_MCP_BLOCKLIST` at its path inside the container, for example `-v "$PWD/blocklist.txt:/srv/blocklist.txt:ro" -e WX_MCP_BLOCKLIST=/srv/blocklist.txt`.

- The hosted server runs this image on Google Cloud Run; setup and deploy steps are in [cloud_run.md](cloud_run.md).

## Limitations

- **One process.** The chart CSVs and PNGs (each kept for one hour) and the call counts live in this process's memory. A restart drops them, and a second copy of the server would keep its own, so limits would multiply and CSV links would fail when a request lands on the other copy. Run a single instance until these move to shared storage.

- **No MCP sessions.** The server runs stateless: each request stands alone, and nothing from it (such as a chart's image) is kept after the reply, apart from the chart CSVs and PNGs. The process also keeps station details for a day and idle warehouse sessions for up to an hour, shared by all users, so a call skips those lookups and the connect; neither holds anything about a user. Conversation memory is the client's job: Claude or ChatGPT keeps the chat and sends the model the history, while the server only sees single tool calls. Server-to-client features that need a session (progress updates, asking the user mid-tool) aren't available; this server uses none. Subscriptions are off too (`subscriptions/listen` in the newer protocol answers "method not found"): the server never pushes events, since its tools and resources don't change while it runs, and an open listen stream would hold a connection until the host's request time limit.

- **CSV download links need no sign-in.** A browser click carries no token, so `/csv/...` is open to anyone with the link: its id is long and random and it lasts an hour, but anyone you forward it to can download that CSV until then. The data is public weather observations. Chart links work the same way. Since neither route checks who's asking, each address may open 30 links a minute across both; more get 429 ("Too many links") for the rest of that minute.

- **The first call after an idle spell is slow.** The Free Edition warehouse stops after 10 idle minutes, and its next query waits about 10 seconds for it to start. Free Edition doesn't allow a longer auto-stop, and waking it early doesn't help: clients connect only when a question is sent, a moment before the first call. Warm calls take about 1 to 4 seconds; a chart's queries run up to 6 at once.

## Why the app doesn't use these tools

Both front ends end in the same query dict, checked by the same `wxcore` validation, but they ask the model for it differently:

- **The app** knows its model and prompt. Claude reads the skill (`skills/SKILL.md`), looks up stations and dates with two tools, and submits the whole question as one query JSON (`submit_resolution`). The app checks it once before anything runs, and sends a failed check back to Claude to fix. One flat schema keeps it to 2-3 model calls a question and lets one prompt teach every kind of question.

- **The MCP server** can't know which model calls it or what it has read, and it has no skill to send. Each task-shaped tool carries its own instructions in its description and takes only the fields its question needs, so a model that has never seen the skill is less likely to build a wrong query.
