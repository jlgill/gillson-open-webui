# Open WebUI Upgrade Guide

This guide documents how to safely upgrade Open WebUI when running with Docker and a separate PostgreSQL database.

## Current Stack

| Service | Image | Purpose |
|---------|-------|---------|
| **Open WebUI** | `ghcr.io/jlgill/gillson-open-webui:latest` | AI chat interface |
| **PostgreSQL** | `postgres:16` | Database storage (hosts `openwebui`, `litellm`, `langfuse` DBs) |
| **Ollama** | `ollama/ollama:latest` | Local LLM runtime |
| **llama-swap** | `ghcr.io/mostlygeek/llama-swap:cuda` | GGUF model multiplexer |
| **LiteLLM** | `ghcr.io/berriai/litellm-database:v1.85.1` | LLM gateway (OpenAI-compatible facade for all providers) |
| **Langfuse Web** | `langfuse/langfuse:3` | LLM observability UI/API |
| **Langfuse Worker** | `langfuse/langfuse-worker:3` | Trace ingestion + background migrations |
| **ClickHouse** | `clickhouse/clickhouse-server:24.8` | Langfuse trace store |
| **Redis** | `redis:7.4-alpine` | Langfuse queue (`maxmemory-policy noeviction`) |
| **MinIO** | `minio/minio:RELEASE.2025-04-08T15-41-24Z` | Langfuse S3-compatible blob store |
| **Grafana LGTM** | `grafana/otel-lgtm:latest` | OTEL traces/metrics/logs |
| **Open Terminal** | `ghcr.io/open-webui/open-terminal:latest` | Web terminal |
| **Cloudflared** | `cloudflare/cloudflared:latest` | Cloudflare Tunnel |

> **Upgrade order matters**: when bumping multiple services, upgrade in dependency order — Postgres/ClickHouse/Redis/MinIO → LiteLLM/Langfuse → OWUI. Always back up the `openwebui`, `litellm`, **and** `langfuse` databases with `pg_dump` before any coordinated upgrade.

## Docker Compose File

Primary compose file: `docker-compose.prod.yaml`

## Optional Lens tracing pilot (separate from the Langfuse stack)

This repository's production Compose file does not provision Lens. For an existing
Lens-enabled LiteLLM gateway, use the following opt-in path instead of enabling
the Langfuse filter and custom correlator:

1. Enable native Open WebUI OTEL tracing and LiteLLM's `otel` callback. Send
   both to the **same collector instance** with the `otlp` receiver. Keep W3C
   trace context propagation and the default `litellm` tracer name enabled.
2. Mount [lens-otel.yaml](config/lgtm/lens-otel.yaml) read-only and append
   `--config=/lens-otel.yaml` after the collector's existing `--config` argument.
   This adds a separate trace pipeline; it does not sanitize other exporters.
   Set `LENS_INGEST_KEY` in the collector from a dedicated scoped virtual key,
   never the master or analysis key. Verify the internal gateway hostname
   (`gillson-litellm:4000`), client URL matcher and network before starting.
   Validate the merged config with `otelcol-contrib validate` first.
3. Install [lens_otel_filter.py](config/functions/lens_otel_filter.py) as an
   Open WebUI Filter Function. Enable its `enabled` valve only for a pilot
   with two workspace models sharing a base model. No Langfuse SDK is needed.
   By default the filter records identifiers, names, status and timings only.
   Its `capture_content` valve adds prompts, responses, tool arguments and
   results, truncated at `max_content_chars` but not redacted. `webui_url`
   links each trace to its chat. Temporary and channel chats are not traced.
   The overlay keeps LiteLLM's model messages for every traced turn, whatever
   the valve says; remove the two `gen_ai.*.messages` keys to stop that.
   Filter content also reaches your other trace exporters unless their
   pipeline deletes it. Leave content analysis disabled during the pilot.
4. Verify distinct agent names, a shared base model, and an unbroken
   step -> HTTP client -> gateway -> model chain. Match `litellm.call_id`
   against native spend records; do not add a second model exporter. Verify
   approval resumes, parallel tool failures, and foreground/background delegation.
   `owui.tool_wall_ms` counts overlapping measured intervals once; `owui.tool_work_ms`
   sums them. Estimates are excluded. Skill loading does not imply execution.
   Lens eval runs also require `gen_ai.agent.id` / `gen_ai.agent.name` (from the
   selected workspace model), `deployment.environment` and `agent.version` on the
   root span. Set the `deployment_environment` valve to `lens-eval` for eval runs
   and the `agent_version` valve to the real build SHA; when left empty,
   `WEBUI_BUILD_HASH` is used and `dev-build` is omitted. Both are stamped into the
   root `attrs`; mismatches make Lens record the trial as an error.

For approved [investigations](https://github.com/BerriAI/lens/blob/v0.13.0/docs/analysis.md)
and [model signals](https://github.com/BerriAI/lens/blob/v0.13.0/docs/signals.md),
reuse the Lens server's LiteLLM connection, not a judge in the filter.
Lens 0.13.0 reads the agent's `input.value` and `output.value` via
`openinference.span.kind=AGENT`; tool spans use GenAI attributes. Updating
the filter does not backfill older traces. Developer or Both mode enables
investigations and Developer signals. Review automatic per-agent schedules
and budgets before switching modes. Signals have no Lens spending cap;
saving a judge can send captured steps across the workspace to that provider.

Run `python -m unittest scripts.test_lens_otel` from the repository root.
Turn state is process-local: use one worker for the pilot. Turns without stable
chat/session and message IDs are skipped. The collector uses the early preparation
span and a bounded tail-sampling cache; delayed or split traces can lose spans.
Retry/fallback counters require gateway support. Roll back by disabling the
function and removing only the additional collector config and its key.

## Pre-Upgrade Checklist

- [ ] Check the [CHANGELOG](CHANGELOG.md) for breaking changes
- [ ] Review any migration warnings in release notes
- [ ] Ensure sufficient disk space for backup
- [ ] Note current working version (check container logs or UI)
- [ ] Sync your fork with upstream (see below)

---

## Syncing Your Fork

Before upgrading Docker images, sync your local fork with the upstream Open WebUI repository to get the latest code, migrations, and compose files.

### Step 1: Add Upstream Remote (First Time Only)

```bash
# Check existing remotes
git remote -v

# Add upstream if not present
git remote add upstream https://github.com/open-webui/open-webui.git
```

### Step 2: Fetch Upstream Changes

```bash
git fetch upstream
```

### Step 3: Stash Local Changes (If Any)

```bash
# Check for uncommitted changes
git status

# Stash if needed
git stash
```

### Step 4: Merge Upstream into Your Branch

```bash
# Ensure you're on main branch
git checkout main

# Merge upstream changes
git merge upstream/main
```

### Step 5: Resolve Conflicts (If Any)

If there are merge conflicts:

1. Open conflicted files and resolve manually
2. Stage resolved files: `git add <file>`
3. Complete the merge: `git commit`

Common conflict locations:
- `docker-compose.*.yaml` - custom environment variables
- `backend/open_webui/config.py` - custom configurations

### Step 6: Apply Stashed Changes

```bash
# If you stashed changes earlier
git stash pop
```

### Step 7: Push to Your Fork

```bash
git push origin main
```

---

## Upgrade Procedure

### Step 1: Define Target Image Strategy

Use one of these strategies per upgrade:

- **Versioned (recommended for production):** `ghcr.io/jlgill/gillson-open-webui:vX.Y.Z`
- **Rolling:** `ghcr.io/jlgill/gillson-open-webui:latest`

For upstream release adoption (example: `v0.9.2`), use the versioned strategy.

### Step 2: Build and Publish to Custom GHCR Before Runtime Changes

**Important**: Runtime upgrades must not begin until the target image exists in `ghcr.io/jlgill/gillson-open-webui`.

For a versioned release target (`vX.Y.Z`):

```bash
# Sync tags
git fetch upstream --tags
git fetch origin --tags

# Ensure release tag exists locally (fetch specific tag if needed)
git tag -l vX.Y.Z
git fetch upstream tag vX.Y.Z

# Check whether origin already has the tag
git ls-remote --tags origin vX.Y.Z

# If missing in origin, push tag to trigger docker-build workflow (v* trigger)
git push origin refs/tags/vX.Y.Z
```

For rolling `latest` strategy:

```bash
# Ensure main is up to date, then push to trigger docker-build workflow
git checkout main
git push origin main
```

Monitor workflow:

```text
https://github.com/jlgill/gillson-open-webui/actions/workflows/docker-build.yaml
```

Verify publish completed for the exact target before proceeding:

```bash
# Versioned
docker manifest inspect ghcr.io/jlgill/gillson-open-webui:vX.Y.Z

# Rolling
docker manifest inspect ghcr.io/jlgill/gillson-open-webui:latest
```

If manifest inspect fails, stop here and troubleshoot CI publish first.

### Step 3: Pin Compose to the Verified Target

If using versioned strategy, update [docker-compose.prod.yaml](docker-compose.prod.yaml) to the exact verified tag.

Example:

```yaml
open-webui:
	image: ghcr.io/jlgill/gillson-open-webui:vX.Y.Z
```

If using rolling strategy, keep `:latest` intentionally.

### Step 4: Backup the Database

**Critical**: Always backup before stopping containers.

```powershell
# Windows (PowerShell)
docker exec -t owui-postgres pg_dump -U postgres openwebui > "openwebui_backup_$(Get-Date -Format 'yyyy-MM-dd').sql"

# Verify backup was created and non-zero
Get-ChildItem openwebui_backup*.sql | Select-Object Name, Length, LastWriteTime
```

```bash
# Linux/macOS
docker exec -t owui-postgres pg_dump -U postgres openwebui > "openwebui_backup_$(date +%F).sql"

# Verify backup
ls -la openwebui_backup*.sql
```

### Step 5: Stop All Containers

```bash
docker compose -f docker-compose.prod.yaml down
```

Verify all containers are stopped:
```bash
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
```

### Step 6: Pull Target Images

```bash
docker compose -f docker-compose.prod.yaml pull
```

This updates:
- `ghcr.io/jlgill/gillson-open-webui:<target-tag>` (custom fork image — verified in Step 2)
- `postgres:16` (minor updates only)
- `ollama/ollama:latest`

### Step 7: Start Containers

```bash
docker compose -f docker-compose.prod.yaml up -d
```

### Step 8: Verify Migrations

Open WebUI automatically runs Alembic migrations on startup. Check the logs:

```bash
docker compose -f docker-compose.prod.yaml logs open-webui --tail 100
```

Look for lines like:
```
INFO  [alembic.runtime.migration] Running upgrade xxxx -> yyyy, Migration description
```

### Step 9: Verify Health Status

```bash
docker ps --format "table {{.Names}}\t{{.Image}}\t{{.Status}}"
```

All containers should show `(healthy)` status.

### Step 10: Test the Application

1. Access Open WebUI at `http://localhost:3000`
2. Verify you can log in
3. Check that existing chats are accessible
4. Test creating a new chat
5. Verify any custom settings/configurations

---

## Rollback Procedure

If the upgrade fails or causes issues:

### Step 1: Stop Containers

```bash
docker compose -f docker-compose.prod.yaml down
```

### Step 2: Restore Database Backup

```powershell
# Windows (PowerShell)
Get-Content openwebui_backup_YYYY-MM-DD.sql | docker exec -i owui-postgres psql -U postgres openwebui
```

```bash
# Linux/macOS
cat openwebui_backup_YYYY-MM-DD.sql | docker exec -i owui-postgres psql -U postgres openwebui
```

### Step 3: Run Previous Version

Edit [docker-compose.prod.yaml](docker-compose.prod.yaml) and pin the previously known-good custom image tag, then start services:

```bash
docker compose -f docker-compose.prod.yaml up -d
```

---

## Troubleshooting

### Migration Errors

Check full logs for errors:
```bash
docker compose -f docker-compose.prod.yaml logs open-webui 2>&1 | grep -i "error\|alembic\|migration"
```

### Container Won't Start

Check for startup errors:
```bash
docker compose -f docker-compose.prod.yaml logs open-webui
```

### Database Connection Issues

Verify PostgreSQL is healthy:
```bash
docker exec -it owui-postgres pg_isready -U postgres -d openwebui
```

### Reset to Clean State (Data Loss!)

Only use if you want to start fresh:
```bash
docker compose -f docker-compose.prod.yaml down -v
docker compose -f docker-compose.prod.yaml up -d
```

---

## Volume Locations

| Volume | Contents |
|--------|----------|
| `postgres-data` | PostgreSQL database files |
| `open-webui` | Uploaded files, vector DB, cache |
| `ollama` | Downloaded LLM models |

To find volume paths:
```bash
docker volume inspect open-webui_postgres-data
```

---

## Environment Variables

Key variables in `docker-compose.prod.yaml`:

| Variable | Default | Description |
|----------|---------|-------------|
| `OLLAMA_DOCKER_TAG` | `latest` | Ollama image tag |
| `OPEN_WEBUI_PORT` | `3000` | Host port for web UI |
| `DATABASE_USER` | `postgres` | PostgreSQL username |
| `DATABASE_PASSWORD` | `openwebui` | PostgreSQL password |
| `DATABASE_NAME` | `openwebui` | PostgreSQL database name |

---

## Backup Schedule Recommendation

| Frequency | Backup Type |
|-----------|-------------|
| Daily | Database dump (`pg_dump`) |
| Weekly | Full volume backup |
| Before upgrades | Database dump + verify |

### Critical Volumes (must back up)

| Volume | Service | Why |
|--------|---------|-----|
| `mcpo-tokens` | `owui-mcpo` | OAuth tokens for MCP servers (ClickUp). Losing it = re-auth ceremony. |
| `playwright-mcp-profile` | `owui-playwright-mcp` | Browser user-data-dir with cookies/login sessions for job sites (LinkedIn, Greenhouse, Workday). Losing it = re-auth on every site. |

> These volumes are not covered by `pg_dump`. Back them up with `docker run --rm -v <volume>:/data -v $(pwd)/backups:/backup alpine tar czf /backup/<volume>_<date>.tar.gz -C /data .`

### Automated Backup Script (Optional)

Create `backup.ps1`:
```powershell
$backupDir = ".\backups"
$date = Get-Date -Format "yyyy-MM-dd_HHmmss"
New-Item -ItemType Directory -Force -Path $backupDir | Out-Null
docker exec -t owui-postgres pg_dump -U postgres openwebui > "$backupDir\openwebui_$date.sql"
# Keep only last 7 backups
Get-ChildItem "$backupDir\*.sql" | Sort-Object LastWriteTime -Descending | Select-Object -Skip 7 | Remove-Item
```

---

## Additional Resources

- [Open WebUI Documentation](https://docs.openwebui.com/)
- [Open WebUI GitHub](https://github.com/open-webui/open-webui)
- [Troubleshooting Guide](TROUBLESHOOTING.md)
- [Changelog](CHANGELOG.md)

---

*Last updated: February 2026*
