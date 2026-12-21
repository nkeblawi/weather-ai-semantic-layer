# Hosting the MCP server on Google Cloud Run

The MCP server (`wx_mcp`) runs on Google Cloud Run as two services built from the same image, one per environment. Each is one small container: 1 vCPU, 1 GiB, scaled to zero when idle, and at most one instance (the call counts and chart CSVs live in the process's memory, see [mcp_server.md](mcp_server.md#limitations)). At the expected traffic both stay within Cloud Run's free monthly allowance.

| Setting | dev | prod |
|---|---|---|
| Service | `weather-mcp-dev` | `weather-mcp` |
| Catalog | `weather_dev` | `weather` |
| Public address | `https://weather-mcp-dev-PROJECT_NUMBER.us-east4.run.app/mcp` | `https://mcp.wxai.dev/mcp` |
| Sign-in | WorkOS staging | WorkOS production (email, Google, GitHub, Microsoft) |
| Databricks principal | the dev app service principal | the prod MCP service principal (read-only, see [governance.md](governance.md)) |
| Uncommitted changes | allowed, image tagged `-dirty` | refused |

Both share the project `PROJECT_ID` (number `PROJECT_NUMBER`, from `gcloud projects describe PROJECT_ID --format='value(projectNumber)'`), the region `us-east4` (Ashburn, Virginia) and the image repository `us-east4-docker.pkg.dev/PROJECT_ID/weather/weather-mcp`.

`PROJECT_ID` and `PROJECT_NUMBER` stand for the real values, which are kept out of this public doc (the address is built from the project number); the deploy script holds them. Part 1 is done once per project, Part 2 once per environment. Part 3, the deploy, is `.cicd/deploy_mcp_cloud_run.sh`, which is kept locally (`.cicd/` is gitignored).

## Part 1: one-time setup

1. **Install the gcloud CLI** and sign in:

   ```bash
   brew install --cask gcloud-cli
   echo 'source "$(brew --prefix)/share/google-cloud-sdk/path.zsh.inc"' >> ~/.zshrc
   gcloud auth login
   gcloud config set project PROJECT_ID
   ```

   If the install fails with "Could not create directory ~/.config/gcloud: Permission denied", `~/.config` is owned by root (left by an old `sudo` command). Fix it with `sudo chown -R "$USER":staff ~/.config` and run `brew reinstall --cask gcloud-cli`.

2. **Link a billing account** to the project in the console (Billing, then My projects, then Change billing). Cloud Run requires one even within the free allowance.

3. **Set budgets** in the console (Billing, then Budgets & alerts):

   - A budget with a limit on Cloud Run, the service nearly all cost would come from.

   - An alert-only budget on all services for this project, with email alerts, to catch anything else (the domain, DNS, image scanning and storage).

4. **Enable the services** (Cloud Run, Artifact Registry, Secret Manager):

   ```bash
   gcloud services enable run.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com
   ```

   Enabling a service costs nothing; only what it stores or runs is billed. Many others are on by default in a new project and can stay on.

5. **Create the image repository** and let Docker push to it:

   ```bash
   gcloud artifacts repositories create weather --repository-format=docker --location=us-east4
   gcloud auth configure-docker us-east4-docker.pkg.dev
   ```

6. **Store the settings shared by both environments** (the Databricks host and the warehouse path) in Secret Manager, read straight from `.env` without printing them:

   ```bash
   for pair in DATABRICKS_SERVER:databricks-server DATABRICKS_HTTP:databricks-http; do grep "^${pair%%:*}=" .env | cut -d= -f2- | tr -d '"\n' | gcloud secrets create "${pair#*:}" --data-file=-; done
   ```

7. **Give each service its own runtime account**, which can read only its environment's secrets and the shared ones. Never use the default compute account: it comes with the project-wide Editor role, which reaches every secret. Create the two accounts, grant each its secrets one by one, then take every role away from the default account (nothing in the project runs as it):

   ```bash
   gcloud iam service-accounts create wx-mcp-dev --display-name="Weather MCP server (dev)"
   gcloud iam service-accounts create wx-mcp-prod --display-name="Weather MCP server (prod)"
   for s in databricks-server databricks-http databricks-client-dev databricks-secret-dev wx-mcp-issuer-dev; do gcloud secrets add-iam-policy-binding $s --member="serviceAccount:wx-mcp-dev@PROJECT_ID.iam.gserviceaccount.com" --role=roles/secretmanager.secretAccessor; done
   for s in databricks-server databricks-http databricks-client databricks-secret wx-mcp-issuer; do gcloud secrets add-iam-policy-binding $s --member="serviceAccount:wx-mcp-prod@PROJECT_ID.iam.gserviceaccount.com" --role=roles/secretmanager.secretAccessor; done
   gcloud projects remove-iam-policy-binding PROJECT_ID --member="serviceAccount:PROJECT_NUMBER-compute@developer.gserviceaccount.com" --role=roles/editor
   ```

   Run the grants once the secrets exist (Part 2). The deploy script runs each service as its account (`--service-account`). A secret's Permissions tab in Secret Manager shows which account can read it; the dev account has no route to any prod secret.

8. **Create a config bucket per environment** for the blocklist (`wxai-mcp-dev-bkt` and `wxai-mcp-prod-bkt`): private, versioned (every change to the list is kept), with a `blocklist.txt` that blocks nobody, readable only by that environment's runtime account:

   ```bash
   printf '%s\n' '# Users refused every call: one per line, the usage log'"'"'s "user" value. Anything after # is a comment.' > /tmp/blocklist.txt
   for env in dev prod; do
     gcloud storage buckets create gs://wxai-mcp-$env-bkt --location=us-east4 --uniform-bucket-level-access --public-access-prevention
     gcloud storage buckets update gs://wxai-mcp-$env-bkt --versioning
     gcloud storage cp /tmp/blocklist.txt gs://wxai-mcp-$env-bkt/blocklist.txt
     gcloud storage buckets add-iam-policy-binding gs://wxai-mcp-$env-bkt --member="serviceAccount:wx-mcp-$env@PROJECT_ID.iam.gserviceaccount.com" --role=roles/storage.objectViewer
   done
   ```

   The list holds user IDs, so it stays out of the image, the repo and the plain settings. A bucket rather than a secret: it's a data file, not a credential, and a mounted bucket shows edits to the running server.

9. **Docker Desktop**: turn on "Use Rosetta for x86_64/amd64 emulation" (Settings, then General). Cloud Run runs x86-64 images only, and Rosetta makes building one on an Apple Silicon Mac fast (under a minute for this image).

## Part 2: each environment

Every connection setting comes from Secret Manager; `.env` is for local runs only. The server reads the same variable names in every environment, and only the secret names differ (dev's end in `-dev`, prod's have no suffix):

| Variable the server reads | dev secret | prod secret |
|---|---|---|
| `DATABRICKS_SERVER` | `databricks-server` (shared) | `databricks-server` (shared) |
| `DATABRICKS_HTTP` | `databricks-http` (shared) | `databricks-http` (shared) |
| `DATABRICKS_CLIENT` | `databricks-client-dev` | `databricks-client` |
| `DATABRICKS_SECRET` | `databricks-secret-dev` | `databricks-secret` |
| `WX_MCP_ISSUER` | `wx-mcp-issuer-dev` | `wx-mcp-issuer` |

Only two settings are plain: `WX_CATALOG` and `WX_MCP_RESOURCE` (the public address, so sign-in is on from the first start). The deploy script sets both.

### dev

1. **Store the dev secrets**: `.env` holds the dev values, so copy them across without printing them:

   ```bash
   for pair in DATABRICKS_CLIENT:databricks-client-dev DATABRICKS_SECRET:databricks-secret-dev WX_MCP_ISSUER:wx-mcp-issuer-dev; do grep "^${pair%%:*}=" .env | cut -d= -f2- | tr -d '"\n' | gcloud secrets create "${pair#*:}" --data-file=-; done
   ```

2. **Deploy once** (Part 3) to create the service and its address.

3. **Register the address with WorkOS staging**: add `https://weather-mcp-dev-PROJECT_NUMBER.us-east4.run.app/mcp` as a Resource Indicator and make it the default. Keep `http://localhost:8000/mcp` there for local tests. Without it, claude.ai shows "couldn't finish connecting" and the server only logs 401s.

### prod

In the commands below, `CLIENT_ID` stands for the prod MCP principal's client ID (its application ID) and `AUTHKIT_DOMAIN` for the WorkOS production AuthKit domain (`something.authkit.app`).

1. **Create a read-only Databricks service principal** for the MCP server, separate from the Streamlit app's (Settings, then Identity and access, then Service principals). Entitlements: Databricks SQL access only, no workspace access. Give it **Can use** on the SQL warehouse (the warehouse's Permissions).

2. **Grant it read access** to the serving layer only, in the SQL editor as the catalog owner. Every query the server runs reads `analytics` (tables and the `answer_query` and `lookup_station` functions), and it writes nothing:

   ```sql
   GRANT USE CATALOG ON CATALOG weather TO `CLIENT_ID`;
   GRANT USE SCHEMA, SELECT, EXECUTE ON SCHEMA weather.analytics TO `CLIENT_ID`;
   SHOW GRANTS `CLIENT_ID` ON SCHEMA weather.analytics;
   ```

   It has no grants on `app`, so it can't read or change the app's users or chat history.

3. **Generate its OAuth secret** (the principal's Secrets tab): BI Tools, scope `sql` at the unrestricted level. "Restricted query" is too narrow: it refuses the server's function calls. A secret limited to `sql` refuses a token for all APIs, the Databricks SDK's default, so the prod service sets `DATABRICKS_SCOPES=sql` (the deploy script does this). The lifetime is at most 730 days; rotate it before it expires by adding a new version of `databricks-secret` and deploying.

4. **Set up WorkOS production** (switch the dashboard to Production): under Connect, then Configuration, turn on Client ID Metadata Documents and Dynamic Client Registration, both with "allow registration" and 5-minute tokens, as in staging. Add `https://mcp.wxai.dev/mcp` as a Resource Indicator and make it the default. Leave WorkOS's own custom domain off (it's paid and only changes the sign-in page's address).

5. **Store the prod secrets.** The client ID and secret go in at hidden prompts, so nothing shows on screen or lands in the shell history; the issuer is public and comes from WorkOS's discovery document:

   ```bash
   read -rs "v?client ID: " && echo && printf %s "$v" | gcloud secrets create databricks-client --data-file=-; unset v
   read -rs "v?client secret: " && echo && printf %s "$v" | gcloud secrets create databricks-secret --data-file=-; unset v
   curl -s "https://AUTHKIT_DOMAIN/.well-known/oauth-authorization-server" | python3 -c "import json,sys; print(json.load(sys.stdin)['issuer'], end='')" | gcloud secrets create wx-mcp-issuer --data-file=-
   ```

   (`read -rs "v?prompt"` is zsh; in bash use `read -rsp "prompt" v`.) If a secret already exists, use `gcloud secrets versions add NAME --data-file=-` instead, then disable the old version with `gcloud secrets versions disable N --secret=NAME`.

6. **Check** with `.cicd/deploy_mcp_cloud_run.sh --env prod --dry-run`: it lists any secret still missing.

7. **Deploy once** (Part 3, `--env prod`) to create the service. It answers only at `mcp.wxai.dev`: the host check allows only the `WX_MCP_RESOURCE` host.

8. **Map the domain.** `wxai.dev` is registered with Cloud Domains, its DNS is in the Cloud DNS zone `wxai-dev` (DNSSEC on), and it's verified for the Google account. Map the subdomain to the service, then add the record the command prints:

   ```bash
   gcloud beta run domain-mappings create --service=weather-mcp --domain=mcp.wxai.dev --region=us-east4
   gcloud dns record-sets create mcp.wxai.dev. --zone=wxai-dev --type=CNAME --ttl=300 --rrdatas=ghs.googlehosted.com.
   gcloud beta run domain-mappings describe --domain=mcp.wxai.dev --region=us-east4 --format='value(status.conditions[0].status)'
   ```

   The last command prints `True` once Google has issued the HTTPS certificate (about an hour on 2026-12-13). `.dev` is HTTPS-only in every browser, so the address doesn't answer at all until then.

9. **Turn on social sign-in in WorkOS production.** Unlike staging, production can't borrow WorkOS's shared credentials: each provider needs our own OAuth app, with the redirect URI shown on that provider's WorkOS page, and its client ID and secret pasted back into WorkOS.

   - **Google:** in the Google Cloud project, Google Auth Platform: a consent screen (External audience, app name and support email, `workos.com` under authorized domains), then a Web application client. To let anyone sign in, publish it: on Branding, the home page (`https://mcp.wxai.dev/`) and privacy policy (`https://mcp.wxai.dev/privacy`), both served by the server itself (`wx_mcp/pages.py`), with the app's domain (`wxai.dev`) added under authorized domains and no logo (a logo starts Google's brand verification); then Audience, Publish app. With only the basic `openid`, `email` and `profile` scopes it needs no verification. Until it's published it stays in Testing, where only the test users listed on its Audience page can sign in with Google.

   - **GitHub:** Settings, Developer settings, OAuth Apps, New OAuth App, with homepage `https://mcp.wxai.dev` and the WorkOS callback URL. Its secret doesn't expire.

   - **Microsoft:** Azure portal, Microsoft Entra ID, App registrations, with account types "Any Entra ID Tenant + Personal Microsoft accounts" and a Web redirect URI. Its client secret lasts 24 months at most: add a new one in Azure and paste it into WorkOS before it expires, or Microsoft sign-in stops.

10. **Test** from claude.ai and ChatGPT. To test a sign-in method, use a private browser window: a browser already signed in to AuthKit skips the sign-in page.

## Part 3: deploy

From the repo root:

```bash
.cicd/deploy_mcp_cloud_run.sh             # dev
.cicd/deploy_mcp_cloud_run.sh --env prod  # prod
.cicd/deploy_mcp_cloud_run.sh --cache     # quick build reusing cached steps
.cicd/deploy_mcp_cloud_run.sh --dry-run   # show what it would do, change nothing
```

The script checks that each secret exists (by name; it never reads values), builds the image for linux/amd64 from scratch (the latest base image, no cached steps, so each deploy brings in Debian's current security fixes; `--cache` skips this and reuses earlier steps, which suits a quick code or page change but brings in no new fixes), pushes it tagged with the git commit and the environment (`dev` or `prod`, so the registry shows which build each service runs), and deploys it with these settings:

- **Size and scaling:** `--memory=1Gi --cpu=1 --min-instances=0 --max-instances=1`. A soak test (2026-12-13) put the stateless server at about 300-350 MB after 100 chart calls, with no memory held between calls.

- **Settings:** the secrets in the Part 2 table (`--set-secrets`, latest version, read when an instance starts) and the two plain settings (`--set-env-vars`). When a secret changes, add a new version and deploy again.

- **Blocklist:** the environment's bucket mounted read-only at `/srv/config` (`--add-volume`, `--add-volume-mount`), with `WX_MCP_BLOCKLIST=/srv/config/blocklist.txt`. The startup line says `blocklist on`.

- **`--allow-unauthenticated`:** Google doesn't check callers itself; the server's own WorkOS sign-in protects every tool call. Without it no MCP client could reach the server.

Check the startup line after a deploy; it should name the catalog and `sign-in https://...authkit.app`, never `sign-in off`:

```bash
gcloud run services logs read weather-mcp-dev --region=us-east4 --limit=20
```

(`weather-mcp` for prod.) To see only tool calls, without the rest of the log:

```bash
gcloud logging read 'resource.type="cloud_run_revision" AND resource.labels.service_name="weather-mcp" AND jsonPayload.tool:*' --freshness=1h --format='table(jsonPayload.at, jsonPayload.tool, jsonPayload.outcome, jsonPayload.ms)'
```

## Notes

- **Use only the addresses above.** Cloud Run also gives each service a second, random-looking address; the host check refuses it with 421, because it isn't the host in `WX_MCP_RESOURCE`.

- **Bot probes.** Within minutes of the prod certificate being issued, scanners requested thousands of paths such as `/.env` and `/.aws/credentials` (new certificates are published in public logs that bots watch). All got 404: the image holds only `pyproject.toml`, `wxcore/` and `wx_mcp/`. Some background probing continues on any public address.

- **Cold starts.** With scale to zero, the first call after an idle spell can wait for the container to start (about 2 seconds), but most of the wait is the warehouse's own wake-up after 10 idle minutes (about 10 seconds), which happens even when the container is already up. Chart CSV links can also end early when the idle instance shuts down.

- **Blocking a user.** Find their ID in the usage log (the `user` value of their calls), then add it as a line to `blocklist.txt` in that environment's bucket: edit and upload it in the console (Cloud Storage, the bucket, then Upload), or copy it down, edit and copy it back with `gcloud storage cp`. No redeploy: the server rereads the file when it changes, and the blocked user's next call is refused ("this account is blocked from this server"). Tested on dev on 2026-12-14: a block took effect within two minutes, without a restart, and so did removing it. To unblock, delete the line; the bucket keeps every earlier version of the file. A dev ID and a prod ID for the same person differ (WorkOS staging and production), so block in the environment where the calls come from.

- **Vulnerability scanning.** Artifact Registry scans each pushed image (a small fee per image). What's left after a fresh build are Debian packages with no fix released yet; redeploy every month or so to pick up fixes, and raise a pinned Python package when the scan shows a fix for it.

- **Old images.** Each build stores one image (built with `--provenance=false`, so there's no separate index or build record). Delete builds no service runs, to stay inside the free 0.5 GB of storage; the `dev` and `prod` tags mark the ones in use.

- **Cost.** About $0 a month for Cloud Run at a dozen light users (well inside the free allowance), and a few dollars if the daily call cap were reached every day, mostly outbound data for chart images. The call limits and `--max-instances=1` bound it. Small fixed costs: the `wxai.dev` domain (yearly), its Cloud DNS zone, and secrets past the free six.
