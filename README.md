<!--  --># CoRE Stack MCP

FastAPI server that exposes the CoRE Stack public APIs to an MCP client, and writes every call to Postgres.

Cursor (or any other MCP client) connects to this server. The server calls `https://geoserver.core-stack.org` with the caller's API key. Postgres records who called, which tool they used, and whether CoRE Stack accepted the request. The API key itself is not stored.

```text
Cursor  --X-API-Key, X-Client-Name-->  this server  --X-API-Key-->  CoRE Stack /api/v2/
                                              |
                                              +--> Postgres  access_logs, clients
```

## What you need

- Docker, or Python 3.11+ and a Postgres 16 database
- A CoRE Stack API key. Create one at [dashboard.core-stack.org](https://dashboard.core-stack.org/)

## Run with Docker

From this directory:

```bash
docker compose up --build
```

That starts Postgres and the MCP server.

| Service | Address | Login |
| --- | --- | --- |
| MCP | http://127.0.0.1:8081/mcp | CoRE Stack API key in `X-API-Key` |
| Health | http://127.0.0.1:8081/health | none |
| Postgres | `localhost:5433` | user `corestack`, password `corestack`, database `corestack_mcp`. Host port 5433, because 5432 is often already taken |

Check that Postgres is up:

```bash
curl http://127.0.0.1:8081/health
```

A healthy server answers `{"status":"ok"}`.

To stamp a shared upstream key or open the log reader, export these before `docker compose up`:

```bash
export CORE_STACK_API_KEY="your-key"
export ADMIN_TOKEN="choose-a-long-token"
docker compose up --build
```

Prefer a key on each MCP client. `CORE_STACK_API_KEY` is only used when a request arrives without `X-API-Key`.

## Run without Docker

Create the database, then:

```bash
createdb corestack_mcp
cp .env.example .env
python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
uvicorn app.main:app --host 127.0.0.1 --port 8080
```

Tables are created on startup. Edit `.env` if Postgres is not on `localhost:5432` with the user and password in `.env.example`.

## Deploy

Use a Linux server with Docker, a public IP, and a DNS name that points at that IP. Caddy obtains a TLS certificate for that name and proxies `https://<your-host>/mcp` to the app. Postgres stays on the Docker network and is not published to the internet.

1. Copy this repository onto the server.
2. Create the env file and replace every `change-me` and the hostname:

```bash
cp deploy/.env.example deploy/.env
```

`deploy/.env` needs:

| Variable | What to set |
| --- | --- |
| `MCP_HOST` | The DNS name, such as `mcp.core-stack.org`. No `https://` and no path |
| `POSTGRES_PASSWORD` | A long password. Avoid `@`, `:`, `/`, and `?` because it is placed in the database URL |
| `ADMIN_TOKEN` | A long token for reading the access log |
| `CORE_STACK_API_KEY` | Leave empty. Each Cursor user sends their own key |
| `CORE_STACK_BASE_URL` | CoRE Stack API origin this server calls when a client does not send `X-Core-Stack-Base-Url`. Use `https://geoserver.core-stack.org` or `https://uat.core-stack.org:444`. No path |

3. Confirm the DNS record answers with this server's IP, then start the stack from the repository root:

```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d --build
```

4. Check the public health URL:

```bash
curl https://mcp.core-stack.org/health
```

A healthy server answers `{"status":"ok"}`. Caddy can take a minute to issue the certificate on the first start.

5. Point Cursor at the public MCP URL. `X-Core-Stack-Base-Url` is the CoRE Stack API this person calls. It can differ from `CORE_STACK_BASE_URL` on the server.

```json
{
  "mcpServers": {
    "corestack": {
      "url": "https://mcp.core-stack.org/mcp/",
      "headers": {
        "X-API-Key": "<corestack-api-key>",
        "X-Client-Name": "your-name",
        "X-Core-Stack-Base-Url": "https://uat.core-stack.org:444"
      }
    }
  }
}
```

### Change the CoRE Stack endpoint

Two places set the API origin. Neither one includes `/api/v2`.

**Everyone on this server.** Edit `deploy/.env`:

```bash
CORE_STACK_BASE_URL=https://uat.core-stack.org:444
```

Use `https://geoserver.core-stack.org` for the public host. Then recreate the MCP container. A rebuild is not required:

```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.yml up -d
```

That value is the default. Cursor uses it when `X-Core-Stack-Base-Url` is absent.

**One Cursor user.** Change the header and restart Cursor:

```json
"X-Core-Stack-Base-Url": "https://geoserver.core-stack.org"
```

Send `X-API-Key` on that same connection. The header is the host that key is sent to. On your own machine the same header works in `~/.cursor/mcp.json`, and the local default is `CORE_STACK_BASE_URL` in `.env` next to `docker-compose.yml`.

`MCP_HOST` is also the host allowlist. If it does not match the name in the browser or in Cursor, the MCP endpoint answers `421 Misdirected Request` and the reason is only in the container log. Read it with:

```bash
docker compose --env-file deploy/.env -f deploy/docker-compose.yml logs mcp
```

The access log records the caller IP from `X-Forwarded-For` because this stack sets `TRUST_PROXY=true`. Read it with the admin token:

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" https://mcp.core-stack.org/clients
```

To ship a new version, copy the new code to the server and run the same `docker compose up -d --build` command. Postgres data stays in the `pgdata` volume. Tables are created on startup; existing rows are kept.

Do not use the root `docker compose up` command on a public server. That file publishes Postgres on port 5433 with the password `corestack` and turns the host check off.

## Connect from Cursor

Add this to `~/.cursor/mcp.json` and restart Cursor:

```json
{
  "mcpServers": {
    "corestack": {
      "url": "http://127.0.0.1:8081/mcp/",
      "headers": {
        "X-API-Key": "<corestack-api-key>",
        "X-Client-Name": "your-name",
        "X-Core-Stack-Base-Url": "https://uat.core-stack.org:444"
      }
    }
  }
}
```

`X-Client-Name` is the name written in the access log. Give each person or agent their own name when they share one API key.

`X-Core-Stack-Base-Url` chooses which CoRE Stack host this connection calls. Change it to `https://geoserver.core-stack.org` or another host, then restart Cursor. Omit the header to use the server's `CORE_STACK_BASE_URL`. Send `X-API-Key` on the same connection. The server fallback key is only sent to `CORE_STACK_BASE_URL`.

Do not put the API key in a tool argument. The server reads it from the header and forwards it to CoRE Stack.

## How an agent should call data

1. `list_public_apis` to see the route ids, paths, and parameter names.
2. `describe_public_api` with one id (for example `get_tehsil_data`) when you need parameter types, required flags, allowed values (such as all `data=` dataset names), an example call, response fields with units, or code legends.
3. `call_public_api` with that id and a flat `params` object.

Place names must be the State, District, and Tehsil that CoRE Stack uses. Use `list_tehsils(state, district?)` to discover all Pan-India tehsil names and dataset availability flags, or `get_admin_details_by_latlon` when you start with a coordinate. `get_active_locations` lists only CoRE Stack app / KYL-enabled locations and is not a dataset coverage list. Use `get_state_summary` for state-wide or district-wide comparisons across tehsils instead of looping over `get_tehsil_data`.

Example: annual cropping intensity rows for one tehsil.

```json
{
  "api_id": "get_tehsil_data",
  "params": {
    "state": "Uttar Pradesh",
    "district": "Jaunpur",
    "tehsil": "Badlapur",
    "data": "croppingintensity_annual"
  }
}
```

Always pass `data=` with one or two dataset names on `get_tehsil_data` (call `describe_public_api("get_tehsil_data")` for the full list of valid dataset names). Omitting `data` or passing `data=all` is too large for an agent and will be truncated. Pass `fields` on `get_mws_data` and `get_mws_kyl_indicators`, for example `et,runoff`.

Geometry routes (`get_mws_geometries`, `get_village_geometries`, `get_waterbody_geometries`) return feature properties/IDs and bounding boxes (`bbox`) by default. Pass optional `mws_id`, `village_id`, or `uid` (and optional `layer=waterbody|zoi` on `get_waterbody_geometries`) in `params` to fetch a single feature, and pass `"include_geometry": true` on `call_public_api` when full polygon coordinates are required.

Large list responses are paged at complete item boundaries rather than cut mid-JSON. Paging metadata (`complete`, `truncated`, `returned_count`, `total_count`, `offset`, `next_cursor`, and `hint`) appears before `body`. When `complete` is `false` and `next_cursor` is present, call `call_public_api` again with the same `api_id` and `params` plus `"cursor": "<next_cursor>"`, repeating until `next_cursor` is absent before computing totals or averages.

## Routes

| api_id | Parameters | What it returns |
| --- | --- | --- |
| `geocode` (`GET` / `POST`) | `state`, `district`, `block_or_tehsil`, `panchayat`, `village`, `query`, `limit`, or `locations` (1–500) | Resolve Indian place names to canonical SOI (~2020) State/District/Tehsil IDs, Census 2011 + LGD (`01Apr2026`) village & Gram Panchayat codes, guaranteed-interior `(latitude, longitude)`, and `is_active` |
| `list_tehsils` | `state`, `district`, `dataset` (`district`, `dataset` optional) | Every SOI tehsil in a state/district with IDs, MWS/layer counts, app-enabled flag, and dataset availability flags |
| `list_basins` | `include_sub_basins` (optional) | Discovery catalog of all India-WRIS river basins and sub-basins with canonical names, codes, tehsil/MWS counts, areas, and states |
| `describe_basin` | `basin`, `sub_basin`, `include_tehsils`, `state`, `district`, `dataset`, `include_datasets`, `include_mws`, `limit`, `offset` | Detailed profile, overlapping SOI tehsils, dataset flags, and optional paginated deduplicated MWSes for a river basin and/or sub-basin (fuzzy-matched) |
| `get_dataset_coverage` | `dataset`, `state`, `district` (`state`, `district` optional) | Cheap Pan-India per-state or state per-tehsil dataset availability summary |
| `get_state_summary` | `state`, `dataset`, `district`, `fields`, `years` | One server-side area-weighted aggregated row per tehsil across a state/district for one dataset |
| `get_active_locations` | `state`, `district`, `tehsil`, `block` (all optional; `block` aliases `tehsil`) | CoRE Stack app / KYL-enabled locations (not a Pan-India dataset coverage list) |
| `get_admin_details_by_latlon` (`GET` / `POST`) | `latitude`, `longitude`, or `points` (1–500) | State, District, and Tehsil names for one point (`GET`) or up to 500 points (`POST`) |
| `get_mwsid_by_latlon` (`GET` / `POST`) | `latitude`, `longitude`, or `points` (1–500) | Micro-watershed `uid` (+ State, District, Tehsil, and in batch `POST`: `watershed_code` and river `basin`/`sub_basin`) |
| `get_villageid_by_latlon` (`GET` / `POST`) | `latitude`, `longitude`, or `points` (1–500) | Village ID (`village_id`), `village_name`, and State/District/Tehsil for one point (`GET`) or up to 500 points (`POST`) |
| `get_tehsil_data` | `state`, `district`, `tehsil`, `data`, `summary`, `fields`, `years`, `mws_id`, `compact`, `limit`, `offset` | Tehsil datasets, one row per micro-watershed or one rollup with `summary=tehsil` (always pass one or two names in `data=`) |
| `get_mws_data` | `state`, `district`, `tehsil`, `mws_id`, `fields` | Fortnight evapotranspiration, runoff, and precipitation |
| `get_mws_kyl_indicators` | `state`, `district`, `tehsil`, `mws_id`, `fields` | Know Your Landscape indicators for one micro-watershed |
| `get_generated_layer_urls` | `state`, `district`, `tehsil` | GeoServer (WFS/WCS) or signed local download layer URLs. Open `layer_url` in QGIS or download directly |
| `get_mws_report` | `state`, `district`, `tehsil`, `mws_id` | Watershed report URL |
| `get_mws_geometries` | `state`, `district`, `tehsil`, `mws_id` | Micro-watershed properties/IDs and bounding boxes (one feature with `mws_id`; full polygons with `include_geometry=true`) |
| `get_village_geometries` | `state`, `district`, `tehsil`, `village_id` | Village properties/IDs and bounding boxes (one feature with `village_id`; full polygons with `include_geometry=true`) |
| `get_waterbodies_data_by_admin` | `state`, `district`, `tehsil` | Waterbodies in the tehsil, with seasonal water, zone of influence, and cropping intensity |
| `get_waterbodies_by_latlon` (`GET` / `POST`) | `latitude`, `longitude`, or `points` (1–500), plus optional `limit` (default 5, max 50) | Closest remotely sensed waterbodies with geodesic distances (`distance_m`, `distance_km`) for one point (`GET`) or up to 500 points (`POST`) |
| `get_waterbody_data` | `state`, `district`, `tehsil`, `uid` | One waterbody, same fields as the tehsil list |
| `get_waterbody_geometries` | `state`, `district`, `tehsil`, `uid`, `layer` | Waterbody or Zone-of-Influence (ZOI) properties/IDs and bounding boxes (one feature with `uid`; full polygons with `include_geometry=true`) |

The server refuses any path that is not in this list. To check static parameters against a backend OpenAPI/Swagger document, run `python -m app.catalog <openapi-url-or-file>`. To regenerate `app/generated_docs.py` (dataset names, Swagger parameter docs, and units) from `core-stack-backend`, run `python scripts/generate_catalog_docs.py --github-ref main` (or pass `--backend-dir <path>` for a local checkout).

## Access log

Every request except `GET /health` inserts one row in `access_logs` and updates `clients`. The same line is written to the process log.

`access_logs` stores:

- time, request id, and duration
- `X-Client-Name`
- the API key, its SHA-256 fingerprint, and its last four characters
- source IP, user agent, and `X-Forwarded-For` when `TRUST_PROXY=true`
- HTTP method, path, and status code
- MCP method (`initialize`, `tools/list`, `tools/call`), tool name, and arguments
- outcome: `success`, `client_error`, `upstream_error`, `missing_api_key`, or `error`
- CoRE Stack status code and response size

Argument fields named `api_key`, `token`, `password`, `secret`, or `authorization` are stored as `[redacted]`.

`clients` is one row per API key. A request with no key is grouped by IP, user agent, and client name. Each row has first seen, last seen, request count, and the last tool.

`access_logs`, `user_queries`, and `clients` each store the API key and have an index on `api_key`. `user_queries` stores the person's own question when the agent calls `log_user_query`, or passes `user_query` on the first `call_public_api`. Each row has the text, the time, and that key. The same text from the same key inside two minutes is kept once.

```sql
SELECT created_at, api_key, client_name, query_text
FROM user_queries
ORDER BY created_at DESC;
```

Set `ADMIN_TOKEN`, then:

```bash
curl -H "X-Admin-Token: $ADMIN_TOKEN" http://127.0.0.1:8081/clients
curl -H "X-Admin-Token: $ADMIN_TOKEN" "http://127.0.0.1:8081/access-logs?limit=50"
curl -H "X-Admin-Token: $ADMIN_TOKEN" "http://127.0.0.1:8081/user-queries?limit=50"
```

If `ADMIN_TOKEN` is empty, these routes answer 404.

## Configuration

| Variable | Default | Purpose |
| --- | --- | --- |
| `DATABASE_URL` | `postgresql+asyncpg://corestack:corestack@localhost:5432/corestack_mcp` | Access-log database. Inside Compose the host is `db` |
| `CORE_STACK_BASE_URL` | `https://geoserver.core-stack.org` | Default CoRE Stack host. A connection can override it with `X-Core-Stack-Base-Url` |
| `CORE_STACK_OPENAPI_URL` | empty | Optional OpenAPI/Swagger JSON path (relative to `CORE_STACK_BASE_URL`) or full URL used on startup to sync whitelisted route parameters |
| `CORE_STACK_API_KEY` | empty | Fallback key when the request has no `X-API-Key` |
| `MCP_ALLOWED_HOSTS` | empty | Hostnames this server accepts. Empty means localhost only |
| `ADMIN_TOKEN` | empty | Required to read `/access-logs` and `/clients` |
| `UPSTREAM_TIMEOUT_SECONDS` | `120` | Timeout for one CoRE Stack request |
| `MAX_RESPONSE_CHARS` | `60000` | Per-page character budget for JSON responses; large lists are paged at complete item boundaries with `complete`, `returned_count`, `total_count`, `offset`, `next_cursor`, and `hint` before `body` |
| `TRUST_PROXY` | `false` | When `true`, the client IP is the first `X-Forwarded-For` hop |
| `LOG_LEVEL` | `INFO` | Process log level |

Leave `MCP_ALLOWED_HOSTS` empty on your machine. The local Compose file sets it to `*` so a container accepts whatever Host header your browser sends. A public server must set it to the real hostname. See [Deploy](#deploy).

## Tests

```bash
pip install -e ".[dev]"
pytest
```

Tests use a local SQLite file, `.pytest_mcp.db`, and do not need Postgres.

To also run every documented route example against a live CoRE Stack API:

```bash
CORE_STACK_LIVE_TEST=1 CORE_STACK_API_KEY="your-key" pytest -v tests/test_examples.py -k live
```

## Layout

```text
app/main.py                    FastAPI app, /health, /access-logs, /clients
app/mcp_app.py                 MCP tools
app/catalog.py                 Allowed CoRE Stack routes, rich schema docs, and OpenAPI sync
app/generated_docs.py          Backend-derived dataset names, Swagger parameter docs, and units
app/corestack.py               Upstream HTTP client
app/present.py                 Geometry compaction, cursor paging, and JSON-safe response truncation
app/middleware.py              Reads the caller and writes the access log
app/models.py                  access_logs and clients tables
scripts/generate_catalog_docs.py  Generates app/generated_docs.py from core-stack-backend
docker-compose.yml             Postgres and the MCP server, for your own machine
deploy/docker-compose.yml      Public server: Caddy, private Postgres, host allowlist
```
