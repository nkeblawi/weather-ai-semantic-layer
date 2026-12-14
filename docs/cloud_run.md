# Hosting the MCP server on Google Cloud Run

The MCP server (`wx_mcp`) runs on Google Cloud Run as one small container: 1 vCPU, 1 GiB, scaled to zero when idle, and at most one instance (the call counts and chart CSVs live in the process's memory, see [mcp_server.md](mcp_server.md#limitations)). At the expected traffic it stays within Cloud Run's free monthly allowance.

| Setting | Value |
|---|---|
| Project | `PROJECT_ID` (number `PROJECT_NUMBER`), from `gcloud projects describe PROJECT_ID --format='value(projectNumber)'` |
| Region | `us-east4` (Ashburn, Virginia) |
| Service | `weather-mcp` |
| Image | `us-east4-docker.pkg.dev/PROJECT_ID/weather/weather-mcp` |
| Public address | `https://weather-mcp-PROJECT_NUMBER.us-east4.run.app/mcp` |

`PROJECT_ID` and `PROJECT_NUMBER` stand for the real values, which are kept out of this public doc (the public address is built from the project number); the deploy script holds them. Part 1 is done once per project. Part 2, the deploy, is `.cicd/deploy_mcp_cloud_run.sh`, which is kept locally (`.cicd/` is gitignored); its steps are listed in Part 2.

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

   - An alert-only budget on all services for this project at $5-10, with email alerts at 50%, 90% and 100%, to catch anything else (image storage, for example). A budget scoped to all services can only alert, not cap.

4. **Enable the services** (Cloud Run, Artifact Registry, Secret Manager):

   ```bash
   gcloud services enable run.googleapis.com artifactregistry.googleapis.com secretmanager.googleapis.com
   ```

5. **Create the image repository** and let Docker push to it:

   ```bash
   gcloud artifacts repositories create weather --repository-format=docker --location=us-east4
   gcloud auth configure-docker us-east4-docker.pkg.dev
   ```

6. **Store the Databricks client secret** in Secret Manager, read straight from `.env` without printing it, and let Cloud Run's runtime account read it:

   ```bash
   grep '^DATABRICKS_SECRET=' .env | cut -d= -f2- | tr -d '"\n' | gcloud secrets create databricks-secret --data-file=-
   gcloud secrets add-iam-policy-binding databricks-secret --member="serviceAccount:PROJECT_NUMBER-compute@developer.gserviceaccount.com" --role="roles/secretmanager.secretAccessor"
   ```

   When the secret changes, add a new version with the same pipe into `gcloud secrets versions add databricks-secret --data-file=-` and deploy again (the service reads `latest` at startup).

7. **Register the address with WorkOS**: in the WorkOS environment named by `WX_MCP_ISSUER` (staging for now), add `https://weather-mcp-PROJECT_NUMBER.us-east4.run.app/mcp` as a Resource Indicator. Without it, claude.ai shows "couldn't finish connecting" and the server only logs 401s.

8. **Docker Desktop**: turn on "Use Rosetta for x86_64/amd64 emulation" (Settings, then General). Cloud Run runs x86-64 images only, and Rosetta makes building one on an Apple Silicon Mac fast (under a minute for this image).

## Part 2: deploy

From the repo root:

```bash
.cicd/deploy_mcp_cloud_run.sh            # weather_dev
.cicd/deploy_mcp_cloud_run.sh --dry-run  # show what it would do, change nothing
```

The script builds the image for linux/amd64 from scratch (the latest base image, no cached steps, so each deploy brings in Debian's current security fixes), pushes it tagged with the git commit (and `latest`), and deploys it with these settings:

- **Size and scaling:** `--memory=1Gi --cpu=1 --min-instances=0 --max-instances=1`. A soak test (2026-12-13) put the stateless server at about 300-350 MB after 100 chart calls, with no memory held between calls.

- **Settings:** the Databricks host, warehouse path and client ID, and the WorkOS issuer come from `.env`. `WX_CATALOG` comes from `--catalog` (default `weather_dev`). `WX_MCP_RESOURCE` is the public address above, so sign-in is on from the first start. The client secret comes from Secret Manager (`--set-secrets`), never from a plain setting.

- **`--allow-unauthenticated`:** Google doesn't check callers itself; the server's own WorkOS sign-in protects every tool call. Without it no MCP client could reach the server.

Check the startup line after a deploy; it should name the catalog and `sign-in https://...authkit.app`, never `sign-in off`:

```bash
gcloud run services logs read weather-mcp --region=us-east4 --limit=20
```

## Notes

- **Use only the address above.** Cloud Run also gives the service a second, random-looking address; the host check refuses it with 421, because it isn't the host in `WX_MCP_RESOURCE`.

- **Cold starts.** With scale to zero, the first call after an idle spell waits for the container to start, on top of the warehouse's own wake-up (10-20 seconds in all). Chart CSV links can also end early when the idle instance shuts down.

- **No blocklist yet.** `blocklist.txt` isn't in the image, so nobody is blocked. Mount it from Secret Manager before going public.

- **Cost.** About $0 a month at a dozen light users (well inside the free allowance), and a few dollars if the daily call cap were reached every day, mostly outbound data for chart images. The call limits and `--max-instances=1` bound it.

## Before sharing the address

- Deploy with `--catalog weather` (prod data).

- Move sign-in to the production WorkOS environment (`WX_MCP_ISSUER`, and its Resource Indicator).

- Use a read-only Databricks service principal, and store its secret as above.

- Mount the blocklist.

- Give it a readable address on your own domain instead of the run.app one; that address becomes `WX_MCP_RESOURCE` and the WorkOS Resource Indicator.
